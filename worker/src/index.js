// Cloudflare Worker: a cron trigger that starts the odds-dispatch workflow
// with workflow_dispatch at each close-shot aim, then checks D1 and
// re-dispatches once if a shot is missing while its window is still open.
// GitHub's own schedule stays on as the backup. A Worker run and a cron run
// for the same shot never both spend credits: the pipeline claims each shot
// key in D1 (INSERT OR IGNORE) before any Odds API call.

import { decideTick, formatTs, missingShots, shotsAround, MINUTE } from "./plan.js";
import { loadGames } from "./schedule.js";

export const USER_AGENT = "football-film-room-odds-trigger (Cloudflare Worker)";
const RETRY_DELAY_MS = 2000;

export default {
  async scheduled(controller, env, ctx) {
    ctx.waitUntil(runTick({ scheduledTime: controller.scheduledTime, env }));
  },
};

/** One cron tick. Returns a summary for tests and logs. */
export async function runTick({ scheduledTime, env, fetchFn = fetch, sleep = defaultSleep }) {
  const period = Number(env.TICK_MINUTES || "5") * MINUTE;
  const tick = Math.floor(scheduledTime / MINUTE) * MINUTE;
  const summary = { tick: formatTs(tick), primary: [], recheck: [], missing: [], dispatched: null };

  let games;
  try {
    games = await loadGames({ env, nowMs: tick, fetchFn });
  } catch (error) {
    console.error("schedule load failed: " + errorText(error) + "; GitHub cron is the backup for this tick");
    summary.error = "schedule";
    return summary;
  }
  const { primary, recheck } = decideTick(shotsAround(games, tick), tick, period);
  summary.primary = primary.map((s) => s.key);
  summary.recheck = recheck.map((s) => s.key);
  if (primary.length === 0 && recheck.length === 0) return summary;

  let missing = [];
  if (recheck.length > 0) {
    missing = await findMissing(env, recheck, tick);
    summary.missing = missing.map((s) => s.key);
    for (const s of missing) {
      console.error("missing shot " + s.key + " at " + summary.tick + "; window open until " + formatTs(s.closes));
    }
  }

  // One run takes every shot whose aim has arrived, so one dispatch per tick.
  let target = null;
  if (primary.length > 0) {
    target = { trigger: "worker", aim: Math.min(...primary.map((s) => s.aim)) };
  } else if (missing.length > 0) {
    target = { trigger: "worker-recheck", aim: Math.min(...missing.map((s) => s.aim)) };
  }
  if (target === null) {
    console.log("tick " + summary.tick + ": re-check ok for " + summary.recheck.join(", "));
    return summary;
  }
  const inputs = { aim_only: "true", aim: formatTs(target.aim), trigger: target.trigger };
  summary.dispatched = await dispatchWorkflow({ env, inputs, fetchFn, sleep });
  summary.inputs = inputs;
  return summary;
}

/** D1 read of the re-check keys. A D1 error counts every key as missing (fail
 *  open): an extra run is free, because the pipeline's claim guard still
 *  stops a second Odds API call. */
async function findMissing(env, recheck, nowMs) {
  try {
    if (!env.DB) throw new Error("D1 binding DB is not configured");
    const placeholders = recheck.map(() => "?").join(", ");
    const result = await env.DB.prepare(
      "SELECT shot_key, status, snapshot_ts FROM shots WHERE shot_key IN (" + placeholders + ")",
    )
      .bind(...recheck.map((s) => s.key))
      .all();
    return missingShots(recheck, result.results || [], nowMs);
  } catch (error) {
    console.error("D1 re-check failed: " + errorText(error) + "; treating " + recheck.length + " shot(s) as missing");
    return recheck;
  }
}

/** POST .../actions/workflows/<file>/dispatches. Retries once on a network
 *  error or 5xx. Never logs the token. Returns true when GitHub accepted. */
export async function dispatchWorkflow({ env, inputs, fetchFn = fetch, sleep = defaultSleep }) {
  const token = env.GITHUB_TOKEN;
  if (typeof token !== "string" || token.trim() === "") {
    console.error("GITHUB_TOKEN secret is not set; not dispatching");
    return false;
  }
  const repo = env.GITHUB_REPO;
  const workflow = env.WORKFLOW_FILE;
  if (!repo || !workflow) {
    console.error("GITHUB_REPO or WORKFLOW_FILE is not set; not dispatching");
    return false;
  }
  const url = "https://api.github.com/repos/" + repo + "/actions/workflows/" + encodeURIComponent(workflow) + "/dispatches";
  const body = JSON.stringify({ ref: env.GITHUB_REF || "main", inputs, return_run_details: true });
  for (let attempt = 1; attempt <= 2; attempt++) {
    let response;
    try {
      response = await fetchFn(url, {
        method: "POST",
        headers: {
          Authorization: "Bearer " + token.trim(),
          Accept: "application/vnd.github+json",
          "X-GitHub-Api-Version": "2022-11-28",
          "User-Agent": USER_AGENT,
          "Content-Type": "application/json",
        },
        body,
      });
    } catch (error) {
      console.error("dispatch attempt " + attempt + " failed: " + errorText(error));
      if (attempt === 1) {
        await sleep(RETRY_DELAY_MS);
        continue;
      }
      return false;
    }
    if (response.status === 204 || response.status === 200) {
      let where = "";
      if (response.status === 200) {
        try {
          const data = await response.json();
          if (data && data.html_url) where = " " + data.html_url;
        } catch {
          // The run was still created; the link is only for the log.
        }
      }
      console.log("dispatched " + workflow + " (" + inputs.trigger + ", aim " + inputs.aim + "): HTTP " + response.status + where);
      return true;
    }
    let detail = "";
    try {
      detail = (await response.text()).slice(0, 300);
    } catch {
      detail = "";
    }
    console.error("dispatch attempt " + attempt + " got HTTP " + response.status + ": " + detail);
    if (response.status >= 500 && attempt === 1) {
      await sleep(RETRY_DELAY_MS);
      continue;
    }
    return false;
  }
  return false;
}

function errorText(error) {
  return error && error.message ? error.message : String(error);
}

function defaultSleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}
