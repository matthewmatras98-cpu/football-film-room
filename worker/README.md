# football-odds-trigger (Cloudflare Worker)

Starts the odds-dispatch workflow on time, so close shots no longer depend on
GitHub's best-effort `schedule` (Dec 7-11, 2026: about 9% of odds ticks ran, and
no run of any kind started for 13 hours on Dec 10-11).

GitHub's cron lines in `.github/workflows/odds-dispatch.yml` stay on as the backup.

## What it does

One cron trigger, every 5 minutes (UTC). On each tick the Worker:

1. Reads kickoff times from nflverse's public schedule
   (`nflverse/nfldata` `games.csv`, the data the pipeline uses; credit: nflverse).
   It reads only the header and the last 256 KB with HTTP Range requests and
   keeps the parsed games in memory for 30 minutes.
2. Works out the same shots the pipeline plans (`pipeline/football_pipeline/dispatch.py`):
   windows group kickoffs within 25 minutes; A aims at K-60, B at K-15, L at
   K_late-15 (when the window's last kickoff is more than 10 minutes after
   the first); fixed shots at Tue 14:07, Wed 16:07, Sat 16:07 UTC.
3. **Aim tick**: if an aim falls in this tick, it calls
   `POST /repos/matthewmatras98-cpu/football-film-room/actions/workflows/odds-dispatch.yml/dispatches`
   on `main` with inputs `aim_only=true`, `aim=<UTC aim>`, `trigger=worker`.
   The run takes only shots whose aim has arrived and holds the rest (no waiting).
4. **Re-check tick**: at K-50 for A, K-10 for B, K_late-10 for L, slot+15 for a
   fixed shot, it reads the `shots` table in D1. If the shot has no `taken` or
   `skipped` row and no live claim (a claim younger than 15 minutes), and the
   window is still open, it dispatches once more with `trigger=worker-recheck`.
   It logs `missing shot <key>`.
5. At most one dispatch per tick: one run takes every shot that is due.

Aims sit on 5-minute marks for every NFL kickoff time, so a 5-minute cron
fires on the aim minute. An aim off the grid fires on the next tick, never
early.

## Why there is no double fetch

A Worker run and a GitHub cron run for the same shot can both start. The
pipeline claims each shot key in D1 with `INSERT OR IGNORE` on the `shots` primary
key, and reads it back, before any Odds API call. The run that loses the
claim, or finds the shot stored, exits 0 with no call. Concurrency groups
(one per cron line, one per Worker aim) only queue runs; they are not the guard.

## Workers Free fit ($0)

| Limit (Workers Free) | This Worker |
| --- | --- |
| 5 cron triggers per account | 1 |
| 100,000 requests per day | 288 cron invocations per day |
| 50 subrequests per invocation | at most 5 (2 schedule range reads, 1 D1 query, up to 2 GitHub POSTs with the retry) |
| 10 ms CPU per invocation | under 1 ms measured locally to parse the 256 KB tail and plan a tick |
| D1 free reads | at most 1 query per re-check tick, 1 row per shot key |

## Config (`wrangler.toml`)

- `GITHUB_TOKEN`: **Worker secret only** (`npx wrangler@4 secret put GITHUB_TOKEN`). A
  fine-grained token for this repo only, Actions: read and write. There is no
  fallback; without it the Worker logs an error and dispatches nothing.
- `DB`: D1 binding to the pipeline's database. `database_name` and `database_id` are
  placeholders. Fill them in locally before deploying; do not commit them.
- `TICK_MINUTES` must match the cron (5).
- `workers_dev = false`: the Worker has no public URL.

Deploy steps for Matthew: `/workspace/football-app/engineering/worker-deploy-steps.md`
(outside the repo). Merge the PR before deploying: the workflow inputs
`aim_only`, `aim` and `trigger` must be on `main`, or GitHub rejects the dispatch with HTTP 422.

## Tests

No network; fetch and D1 are mocked.

    cd worker && npm test

`test/fixtures/shots-2026-w14-w18.json` is the shot table for Weeks 14-18 built
from `pipeline/tests/fixtures/schedules_2026_reg.csv`. `pipeline/tests/test_dispatch_worker.py`
checks it against the Python planner, and `test/plan.test.js` checks it against this
Worker, so the two cannot drift apart silently.

## Pause or stop

- Pause: set `crons = []` in `wrangler.toml` and run `npx wrangler@4 deploy`, or
  delete the cron in the dashboard (Workers & Pages > football-odds-trigger >
  Settings > Trigger Events).
- Stop for good: `npx wrangler@4 delete` (or delete the Worker in the dashboard), and
  revoke the GitHub token.
