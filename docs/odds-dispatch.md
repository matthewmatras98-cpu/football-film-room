# Odds dispatch: close-shot reliability

`odds-dispatch.yml` takes the close shots that give each game its closing
line: A at K-60 and B at K-15 for every kickoff window, plus L at
K_late-15 when a window's latest kickoff is more than 10 minutes after
its first. Each shot is one `/odds` call, 2 credits. The 5-75 minute
close window used by cards and the grader is unchanged.

## Why this changed (Week 13, Dec 2-8 2026)

- GitHub ran 40 of 464 scheduled odds-dispatch ticks. TNF, the Sunday
  early window, and the SNF A shot got no run at all near their aims.
- The one MNF run slept 26 minutes to A, then its D1 shots read timed
  out. `_perform` did not catch the read `TimeoutError`, so the run
  crashed before any Odds call, and no later tick landed before kickoff.
- A missed window only printed `::warning::`, so the run stayed green.

## What runs now

1. **Bounded retries.** `d1.py` and `odds.py` retry a timeout (read or
   connect) or an HTTP 5xx up to 3 tries in all, after 2 s and then
   5 s. A 4xx is never retried. Errors still never carry the request URL.
   After every wake, the dispatch re-reads D1 shots up to 3 times, after
   15 s and then 30 s.
2. **One run per window.** Each window has its own cron line with two
   or three ticks, about 15 minutes apart, between K-114 and K-74. Any one
   tick that lands is enough. The run sleeps under
   `--wait-max-minutes 110` and takes A, B, and L on their aims
   (`timeout-minutes: 120`).
3. **Duplicate guard.** The concurrency group is the cron string, so a
   window's ticks queue behind each other. GitHub keeps only one pending
   run per group and cancels older pending ones, so the group alone is
   not the guard. Before any Odds API call, including the 0-credit
   `/events`, a run claims each due shot key in D1 with
   `INSERT OR IGNORE`. Only the run whose claim row stuck calls the API.
   A run that loses the claim, or finds the shot already stored, exits 0
   with no call. A claim from a run that died is released on error, or
   it goes stale after 15 minutes and another run may take it.
4. **Missed shots fail red.** A real dispatch, but not `--dry-run`, exits
   1 when a window's A (final at K-40) or B (final at kickoff) has no
   taken or budget-skipped row. It prints `::error::missed close shot <key>`
   and writes a `miss:<key>` row, so each miss turns exactly one run red.
   Windows more than 18 hours past kickoff are ignored. L is not checked,
   because B still gives the late kickoff a close inside 5-75 minutes.

## Window starter lines (UTC)

| Window | Kickoff (UTC) | Starter cron | Ticks | K offsets |
|---|---|---|---|---|
| Thursday night | Fri 01:15 | `21,36,51 23 * * 4` | Thu 23:21, 23:36, 23:51 | K-114, K-99, K-84 |
| Sunday early | Sun 18:00 | `16,31,46 16 * * 0` | 16:16, 16:31, 16:46 | K-104, K-89, K-74 |
| Sunday late (L at 21:25) | Sun 21:05 | `21,36,51 19 * * 0` | 19:21, 19:36, 19:51 | K-104, K-89, K-74 |
| Sunday night | Mon 01:20 | `26,41,56 23 * * 0` | Sun 23:26, 23:41, 23:56 | K-114, K-99, K-84 |
| Monday night | Tue 01:15 | `21,36,51 23 * * 1` | Mon 23:21, 23:36, 23:51 | K-114, K-99, K-84 |
| Saturday late season | Sat 22:00 | `11,26,41 20 * * 6` | 20:11, 20:26, 20:41 | K-109, K-94, K-79 |
| Saturday night | Sun 01:20 | `26,41,56 23 * * 6` | Sat 23:26, 23:41, 23:56 | K-114, K-99, K-84 |
| Christmas early | Fri Dec 25 18:00 | `16,31,46 16 25 12 *` | 16:16, 16:31, 16:46 | K-104, K-89, K-74 |
| Christmas afternoon | Fri Dec 25 21:30 | `41,56 19 25 12 *` | 19:41, 19:56 | K-109, K-94 |
| Christmas night | Sat Dec 26 01:15 | `21,36,51 23 25 12 *` | Fri 23:21, 23:36, 23:51 | K-114, K-99, K-84 |

Every tick is at most 110 minutes before the last aim it must reach
(B, or L for the Sunday late window), so the cap covers it. No tick is
later than K-60, so a single landing tick waits for A at K-60. Phoenix does not observe DST, so these
UTC times do not move. The half-hour and 10-minute fallback lines are
unchanged. They also wait under the same cap and pass the same claim, so
they add chances without extra credits. They also cover flexed kickoffs
and the Tuesday 14:07, Wednesday 16:07, and Saturday 16:07 fixed shots.
`pipeline/tests/test_dispatch_reliability.py` checks Weeks 14-18 from
the repo schedule fixture: every window has at least two starter ticks on
one line, and any single tick alone takes every close shot on its aim.

## Credits

A normal week is 5 windows x (A + B) + 1 L + 3 fixed = 14 `/odds` calls,
or 28 credits. Redundant starts add 0, because a duplicate exits before
any call. A retried `/odds` can cost 2 more credits only when the first
attempt reached the API and its response was lost.

## Residual risk

If GitHub drops every starter tick and every fallback tick from about
K-114 to K-60, the window still misses A. It may still get B from a later
fallback tick, and the miss now fails a run red. Only a scheduler outside
GitHub would remove that dependency, and that is out of scope here.
