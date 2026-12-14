import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import worker, { dispatchWorkflow, runTick, USER_AGENT } from "../src/index.js";
import { clearScheduleCache, DEFAULT_SCHEDULE_URL, TAIL_BYTES } from "../src/schedule.js";

const here = (p) => fileURLToPath(new URL(p, import.meta.url));
const CSV = readFileSync(here("../../pipeline/tests/fixtures/schedules_2026_reg.csv"), "utf8");
const BYTES = new TextEncoder().encode(CSV);
const ms = (iso) => Date.parse(iso);
const TOKEN = "test-token-SENTINEL-never-logged";

// In-memory stand-ins: fetch serves the schedule with Range and records
// GitHub calls; DB mimics the D1 binding's prepare().bind().all().
function makeEnv({ rows = [], dbError = null, noToken = false } = {}) {
  const queries = [];
  const DB = {
    prepare(sql) {
      return {
        bind(...params) {
          return {
            async all() {
              queries.push({ sql, params });
              if (dbError) throw dbError;
              return { results: rows.filter((r) => params.includes(r.shot_key)) };
            },
          };
        },
      };
    },
  };
  const env = {
    TICK_MINUTES: "5",
    GITHUB_REPO: "matthewmatras98-cpu/football-film-room",
    WORKFLOW_FILE: "odds-dispatch.yml",
    GITHUB_REF: "main",
    SCHEDULE_URL: DEFAULT_SCHEDULE_URL,
    DB,
  };
  if (!noToken) env.GITHUB_TOKEN = TOKEN;
  return { env, queries };
}

function makeFetch(githubResponses = [{ status: 204 }], bytes = BYTES) {
  const calls = [];
  let n = 0;
  const fetchFn = async (url, init = {}) => {
    calls.push({ url, init });
    if (url === DEFAULT_SCHEDULE_URL) {
      const range = /bytes=(\d+)-(\d+)/.exec(init.headers.Range);
      const start = Number(range[1]);
      const end = Math.min(Number(range[2]), bytes.length - 1);
      return new Response(bytes.slice(start, end + 1), {
        status: 206,
        headers: { "content-range": "bytes " + start + "-" + end + "/" + bytes.length },
      });
    }
    const next = githubResponses[Math.min(n++, githubResponses.length - 1)];
    if (next instanceof Error) throw next;
    return new Response(next.status === 204 ? null : next.body || "", { status: next.status });
  };
  return { fetchFn, calls, github: () => calls.filter((c) => c.url.startsWith("https://api.github.com/")) };
}

function captureLogs() {
  const lines = [];
  const orig = { log: console.log, error: console.error };
  console.log = (...a) => lines.push(a.join(" "));
  console.error = (...a) => lines.push(a.join(" "));
  return { lines, restore: () => Object.assign(console, orig) };
}

const noSleep = async () => {};

beforeEach(() => clearScheduleCache());

test("dispatches at A's aim with the right URL, headers and inputs", async () => {
  const { env } = makeEnv();
  const f = makeFetch();
  const logs = captureLogs();
  const summary = await runTick({ scheduledTime: ms("2026-12-13T17:00:00Z") + 1234, env, fetchFn: f.fetchFn, sleep: noSleep });
  logs.restore();
  assert.deepEqual(summary.primary, ["A:2026-12-13T18:00:00Z"]);
  const gh = f.github();
  assert.equal(gh.length, 1);
  assert.equal(gh[0].url, "https://api.github.com/repos/matthewmatras98-cpu/football-film-room/actions/workflows/odds-dispatch.yml/dispatches");
  assert.equal(gh[0].init.method, "POST");
  assert.equal(gh[0].init.headers.Accept, "application/vnd.github+json");
  assert.equal(gh[0].init.headers["User-Agent"], USER_AGENT);
  assert.equal(gh[0].init.headers.Authorization, "Bearer " + TOKEN);
  assert.equal(gh[0].init.headers["X-GitHub-Api-Version"], "2022-11-28");
  assert.deepEqual(JSON.parse(gh[0].init.body), {
    ref: "main",
    inputs: { aim_only: "true", aim: "2026-12-13T17:00:00Z", trigger: "worker" },
    return_run_details: true,
  });
  // Schedule: a header range read plus one tail range read of at most 256 KB.
  const sched = f.calls.filter((c) => c.url === DEFAULT_SCHEDULE_URL);
  assert.equal(sched.length, 2);
  const [, a, b] = /bytes=(\d+)-(\d+)/.exec(sched[1].init.headers.Range).map(Number);
  assert.ok(b - a + 1 <= TAIL_BYTES);
  assert.ok(!logs.lines.join("\n").includes(TOKEN));
});

test("quiet ticks make no GitHub or D1 call, and the schedule is cached", async () => {
  const { env, queries } = makeEnv();
  const f = makeFetch();
  for (const iso of ["2026-12-16T09:00:00Z", "2026-12-16T09:05:00Z", "2026-12-16T09:10:00Z"]) {
    const summary = await runTick({ scheduledTime: ms(iso), env, fetchFn: f.fetchFn, sleep: noSleep });
    assert.equal(summary.dispatched, null);
  }
  assert.equal(f.github().length, 0);
  assert.equal(queries.length, 0);
  assert.equal(f.calls.length, 2);
});

test("re-check: shot present means no re-dispatch", async () => {
  const { env, queries } = makeEnv({ rows: [{ shot_key: "A:2026-12-13T18:00:00Z", status: "taken", snapshot_ts: "2026-12-13T17:01:00Z" }] });
  const f = makeFetch();
  const logs = captureLogs();
  const summary = await runTick({ scheduledTime: ms("2026-12-13T17:10:00Z"), env, fetchFn: f.fetchFn, sleep: noSleep });
  logs.restore();
  assert.deepEqual(summary.recheck, ["A:2026-12-13T18:00:00Z"]);
  assert.deepEqual(summary.missing, []);
  assert.equal(f.github().length, 0);
  assert.equal(queries.length, 1);
  assert.match(queries[0].sql, /^SELECT shot_key, status, snapshot_ts FROM shots WHERE shot_key IN \(\?\)$/);
  assert.deepEqual(queries[0].params, ["A:2026-12-13T18:00:00Z"]);
});

test("re-check: missing shot is re-dispatched once while the window is open", async () => {
  const { env } = makeEnv();
  const f = makeFetch();
  const logs = captureLogs();
  const summary = await runTick({ scheduledTime: ms("2026-12-13T17:50:00Z"), env, fetchFn: f.fetchFn, sleep: noSleep });
  logs.restore();
  assert.deepEqual(summary.missing, ["B:2026-12-13T18:00:00Z"]);
  const gh = f.github();
  assert.equal(gh.length, 1);
  assert.deepEqual(JSON.parse(gh[0].init.body).inputs, { aim_only: "true", aim: "2026-12-13T17:45:00Z", trigger: "worker-recheck" });
  assert.ok(logs.lines.some((l) => l.startsWith("missing shot B:2026-12-13T18:00:00Z")));
});

test("re-check: a live claim counts as present, a stale one does not", async () => {
  const live = makeEnv({ rows: [{ shot_key: "B:2026-12-13T18:00:00Z", status: "claim:1.1.a", snapshot_ts: "2026-12-13T17:46:00Z" }] });
  let f = makeFetch();
  let logs = captureLogs();
  await runTick({ scheduledTime: ms("2026-12-13T17:50:00Z"), env: live.env, fetchFn: f.fetchFn, sleep: noSleep });
  logs.restore();
  assert.equal(f.github().length, 0);
  clearScheduleCache();
  const stale = makeEnv({ rows: [{ shot_key: "B:2026-12-13T18:00:00Z", status: "claim:1.1.a", snapshot_ts: "2026-12-13T17:30:00Z" }] });
  f = makeFetch();
  logs = captureLogs();
  await runTick({ scheduledTime: ms("2026-12-13T17:50:00Z"), env: stale.env, fetchFn: f.fetchFn, sleep: noSleep });
  logs.restore();
  assert.equal(f.github().length, 1);
});

test("a D1 error fails open: one re-dispatch (the pipeline's claim still guards credits)", async () => {
  const { env } = makeEnv({ dbError: new Error("D1_ERROR: network") });
  const f = makeFetch();
  const logs = captureLogs();
  const summary = await runTick({ scheduledTime: ms("2026-12-13T17:10:00Z"), env, fetchFn: f.fetchFn, sleep: noSleep });
  logs.restore();
  assert.deepEqual(summary.missing, ["A:2026-12-13T18:00:00Z"]);
  assert.equal(f.github().length, 1);
  assert.ok(logs.lines.some((l) => l.startsWith("D1 re-check failed")));
});

test("L's aim (K_late-15) for the 21:05/21:25 window dispatches once", async () => {
  const { env } = makeEnv();
  const f = makeFetch();
  const logs = captureLogs();
  const summary = await runTick({ scheduledTime: ms("2026-12-13T21:10:00Z"), env, fetchFn: f.fetchFn, sleep: noSleep });
  logs.restore();
  assert.deepEqual(summary.primary, ["L:2026-12-13T21:25:00Z"]);
  assert.equal(f.github().length, 1);
});

test("fixed Tuesday slot dispatches on the 14:10 tick", async () => {
  const { env } = makeEnv();
  const f = makeFetch();
  const logs = captureLogs();
  const summary = await runTick({ scheduledTime: ms("2026-12-15T14:10:00Z"), env, fetchFn: f.fetchFn, sleep: noSleep });
  logs.restore();
  assert.deepEqual(summary.primary, ["fixed:2026:15:tue"]);
  assert.equal(JSON.parse(f.github()[0].init.body).inputs.aim, "2026-12-15T14:07:00Z");
});

test("no token: logs and never calls GitHub (no fallback)", async () => {
  const { env } = makeEnv({ noToken: true });
  const f = makeFetch();
  const logs = captureLogs();
  const ok = await dispatchWorkflow({ env, inputs: { aim_only: "true", aim: "x", trigger: "worker" }, fetchFn: f.fetchFn, sleep: noSleep });
  logs.restore();
  assert.equal(ok, false);
  assert.equal(f.github().length, 0);
  assert.ok(logs.lines.some((l) => l.includes("GITHUB_TOKEN secret is not set")));
});

test("non-204 is logged; 5xx and network errors retry once; 4xx does not", async () => {
  const inputs = { aim_only: "true", aim: "2026-12-13T17:00:00Z", trigger: "worker" };
  const cases = [
    { responses: [{ status: 502, body: "bad gateway" }, { status: 204 }], ok: true, calls: 2 },
    { responses: [new Error("connect timeout"), { status: 204 }], ok: true, calls: 2 },
    { responses: [{ status: 503 }, { status: 503 }], ok: false, calls: 2 },
    { responses: [{ status: 401, body: '{"message":"Bad credentials"}' }], ok: false, calls: 1 },
    { responses: [{ status: 422, body: '{"message":"Unexpected inputs provided"}' }], ok: false, calls: 1 },
    { responses: [{ status: 200, body: '{"workflow_run_id":1,"html_url":"https://github.com/x/y/actions/runs/1"}' }], ok: true, calls: 1 },
  ];
  for (const c of cases) {
    const { env } = makeEnv();
    const f = makeFetch(c.responses);
    const logs = captureLogs();
    const ok = await dispatchWorkflow({ env, inputs, fetchFn: f.fetchFn, sleep: noSleep });
    logs.restore();
    assert.equal(ok, c.ok, JSON.stringify(c.responses));
    assert.equal(f.github().length, c.calls);
    const text = logs.lines.join("\n");
    assert.ok(!text.includes(TOKEN));
    if (!c.ok && c.calls === 1) assert.match(text, /got HTTP 4\d\d: /);
  }
});

test("schedule failure logs and makes no GitHub call", async () => {
  const { env } = makeEnv();
  const calls = [];
  const fetchFn = async (url) => {
    calls.push(url);
    return new Response("nope", { status: 503 });
  };
  const logs = captureLogs();
  const summary = await runTick({ scheduledTime: ms("2026-12-13T17:00:00Z"), env, fetchFn, sleep: noSleep });
  logs.restore();
  assert.equal(summary.error, "schedule");
  assert.deepEqual(calls, [DEFAULT_SCHEDULE_URL]);
});

test("the scheduled() entry hands the tick to waitUntil", async () => {
  const waited = [];
  const { env } = makeEnv({ noToken: true });
  const origFetch = globalThis.fetch;
  globalThis.fetch = async () => new Response("", { status: 503 });
  const logs = captureLogs();
  await worker.scheduled({ scheduledTime: ms("2026-12-16T09:00:00Z"), cron: "*/5 * * * *" }, env, { waitUntil: (p) => waited.push(p) });
  await Promise.all(waited);
  logs.restore();
  globalThis.fetch = origFetch;
  assert.equal(waited.length, 1);
});

test("an aim and a missing re-check on the same tick dispatch once", async () => {
  // Window 1 at 18:00 (B re-check 17:50) and window 2 at 18:50 (A aim 17:50).
  const csv = "game_id,season,week,gameday,gametime\n2026_15_A_B,2026,15,2026-12-20,13:00\n2026_15_C_D,2026,15,2026-12-20,13:50\n";
  const { env, queries } = makeEnv();
  const f = makeFetch([{ status: 204 }], new TextEncoder().encode(csv));
  const logs = captureLogs();
  const summary = await runTick({ scheduledTime: ms("2026-12-20T17:50:00Z"), env, fetchFn: f.fetchFn, sleep: noSleep });
  logs.restore();
  assert.deepEqual(summary.primary, ["A:2026-12-20T18:50:00Z"]);
  assert.deepEqual(summary.missing, ["B:2026-12-20T18:00:00Z"]);
  assert.equal(queries.length, 1);
  assert.equal(f.github().length, 1);
  assert.deepEqual(JSON.parse(f.github()[0].init.body).inputs, { aim_only: "true", aim: "2026-12-20T17:50:00Z", trigger: "worker" });
});
