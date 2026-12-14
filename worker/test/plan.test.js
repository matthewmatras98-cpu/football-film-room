import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import {
  closeShots,
  decideTick,
  easternOffsetMinutes,
  fixedShots,
  formatTs,
  groupWindows,
  kickoffUtc,
  missingShots,
  parseScheduleRows,
  shotsAround,
  MINUTE,
} from "../src/plan.js";

const here = (p) => fileURLToPath(new URL(p, import.meta.url));
const CSV = readFileSync(here("../../pipeline/tests/fixtures/schedules_2026_reg.csv"), "utf8");
const CONTRACT = JSON.parse(readFileSync(here("./fixtures/shots-2026-w14-w18.json"), "utf8"));
const ms = (iso) => Date.parse(iso);
const PERIOD = 5 * MINUTE;

function fixtureGames(fromIso, toIso) {
  const cut = CSV.indexOf("\n");
  return parseScheduleRows(CSV.slice(0, cut), CSV.slice(cut + 1), ms(fromIso), ms(toIso));
}

function weeks14to18() {
  return fixtureGames("2026-12-01T00:00:00Z", "2027-01-20T00:00:00Z").filter(
    (g) => g.season === 2026 && g.week >= 14 && g.week <= 18,
  );
}

const view = (s) => ({ key: s.key, kind: s.kind, aim: formatTs(s.aim), recheck: formatTs(s.recheck), closes: formatTs(s.closes) });

test("shot table matches the pipeline contract for Weeks 14-18", () => {
  const games = weeks14to18();
  const shots = [...closeShots(games), ...fixedShots(games, ms(CONTRACT.fixed_from), ms(CONTRACT.fixed_to))].map(view);
  assert.deepEqual(shots, CONTRACT.shots);
  assert.equal(CONTRACT.shots.length, 71);
});

test("New York kickoffs convert across the DST change", () => {
  assert.equal(formatTs(kickoffUtc("2026-12-10", "20:15")), "2026-12-11T01:15:00Z");
  assert.equal(formatTs(kickoffUtc("2026-10-25", "13:00")), "2026-10-25T17:00:00Z");
  assert.equal(formatTs(kickoffUtc("2026-11-01", "13:00")), "2026-11-01T18:00:00Z");
  assert.equal(formatTs(kickoffUtc("2026-09-13", "16:25:00")), "2026-09-13T20:25:00Z");
  assert.equal(kickoffUtc("2026-12-10", ""), null);
  assert.equal(kickoffUtc("NA", "13:00"), null);
  // Cross-check the hand-coded rule against the runtime's tz database.
  const fmt = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
  for (let t = ms("2026-01-01T00:00:00Z"); t < ms("2028-01-01T00:00:00Z"); t += 37 * 60 * MINUTE) {
    const parts = Object.fromEntries(fmt.formatToParts(new Date(t)).map((p) => [p.type, p.value]));
    const local = Date.UTC(+parts.year, +parts.month - 1, +parts.day, +parts.hour, +parts.minute);
    const offset = Math.round((local - t) / MINUTE);
    // Skip the ambiguous/skipped hour around each change.
    if (+parts.hour === 1 || +parts.hour === 2) continue;
    assert.equal(easternOffsetMinutes(+parts.year, +parts.month - 1, +parts.day, +parts.hour), offset, new Date(t).toISOString());
  }
});

test("Week 14 windows: the TNF, Sunday, SNF and MNF aims", () => {
  const games = weeks14to18().filter((g) => g.week === 14);
  const windows = groupWindows(games).map((w) => formatTs(w.kickoff));
  assert.deepEqual(windows, [
    "2026-12-11T01:15:00Z",
    "2026-12-13T18:00:00Z",
    "2026-12-13T21:05:00Z",
    "2026-12-14T01:20:00Z",
    "2026-12-15T01:15:00Z",
  ]);
  const late = closeShots(games).filter((s) => s.kind === "L").map(view);
  assert.deepEqual(late, [{ key: "L:2026-12-13T21:25:00Z", kind: "L", aim: "2026-12-13T21:10:00Z", recheck: "2026-12-13T21:15:00Z", closes: "2026-12-13T21:25:00Z" }]);
});

test("a 5-minute cron hits every aim and re-check exactly once", () => {
  const games = weeks14to18();
  const shots = [...closeShots(games), ...fixedShots(games, ms(CONTRACT.fixed_from), ms(CONTRACT.fixed_to))];
  const primaryHits = new Map();
  const recheckHits = new Map();
  for (let tick = ms("2026-12-07T00:00:00Z"); tick <= ms("2027-01-12T00:00:00Z"); tick += PERIOD) {
    const { primary, recheck } = decideTick(shots, tick, PERIOD);
    for (const s of primary) primaryHits.set(s.key, [...(primaryHits.get(s.key) || []), tick]);
    for (const s of recheck) recheckHits.set(s.key, [...(recheckHits.get(s.key) || []), tick]);
  }
  for (const s of shots) {
    const p = primaryHits.get(s.key) || [];
    const r = recheckHits.get(s.key) || [];
    assert.equal(p.length, 1, s.key);
    assert.equal(r.length, 1, s.key);
    // Never early, and on the aim itself when the aim is on a 5-minute mark.
    assert.ok(p[0] >= s.aim && p[0] - s.aim < PERIOD, s.key);
    if (s.kind !== "fixed") assert.equal(p[0], s.aim, s.key);
    assert.ok(r[0] < s.closes, s.key);
  }
  // Fixed slots (14:07, 16:07) fire on the next 5-minute tick, 3 minutes late.
  const tue = shots.find((s) => s.key === "fixed:2026:15:tue");
  assert.equal(formatTs(primaryHits.get(tue.key)[0]), "2026-12-15T14:10:00Z");
});

test("an off-grid aim fires on the next tick, and a closed window gets no re-check", () => {
  const games = [{ gameId: "x", season: 2026, week: 15, kickoff: ms("2026-12-20T18:03:00Z") }];
  const shots = closeShots(games);
  const at = (iso) => decideTick(shots, ms(iso), PERIOD);
  assert.deepEqual(at("2026-12-20T17:00:00Z").primary.map((s) => s.key), []);
  assert.deepEqual(at("2026-12-20T17:05:00Z").primary.map((s) => s.key), ["A:2026-12-20T18:03:00Z"]);
  const late = shots.map((s) => ({ ...s, closes: s.recheck }));
  assert.deepEqual(decideTick(late, ms("2026-12-20T17:15:00Z"), PERIOD).recheck, []);
});

test("missingShots: taken, skipped and a live claim count; a stale claim does not", () => {
  const now = ms("2026-12-13T17:10:00Z");
  const recheck = ["A:1", "A:2", "A:3", "A:4", "A:5"].map((key) => ({ key }));
  const rows = [
    { shot_key: "A:1", status: "taken", snapshot_ts: "2026-12-13T17:00:00Z" },
    { shot_key: "A:2", status: "skipped", snapshot_ts: null },
    { shot_key: "A:3", status: "claim:123.1.ab", snapshot_ts: "2026-12-13T17:01:00Z" },
    { shot_key: "A:4", status: "claim:99.1.cd", snapshot_ts: "2026-12-13T16:50:00Z" },
  ];
  assert.deepEqual(missingShots(recheck, rows, now).map((s) => s.key), ["A:4", "A:5"]);
});

test("schedule parse keeps only rows near now and skips TBD kickoffs", () => {
  const header = "game_id,season,game_type,week,gameday,weekday,gametime,away_team";
  const body = [
    "2026_14_MIN_NE,2026,REG,14,2026-12-10,Thursday,20:15,MIN",
    "2026_01_NE_SEA,2026,REG,1,2026-09-09,Wednesday,20:20,NE",
    "2026_19_TBD,2026,WC,19,2027-01-16,Saturday,,TBD",
    "",
  ].join("\n");
  const games = parseScheduleRows(header, body, ms("2026-12-09T00:00:00Z"), ms("2026-12-12T00:00:00Z"));
  assert.deepEqual(games, [{ gameId: "2026_14_MIN_NE", season: 2026, week: 14, kickoff: ms("2026-12-11T01:15:00Z") }]);
  assert.throws(() => parseScheduleRows("game_id,season", body, 0, 1), /missing column/);
});

test("shotsAround includes fixed slots near the tick", () => {
  const games = fixtureGames("2026-12-10T00:00:00Z", "2026-12-25T00:00:00Z");
  const keys = shotsAround(games, ms("2026-12-15T14:10:00Z")).map((s) => s.key);
  assert.ok(keys.includes("fixed:2026:15:tue"));
  assert.ok(keys.includes("A:2026-12-18T01:15:00Z"));
});
