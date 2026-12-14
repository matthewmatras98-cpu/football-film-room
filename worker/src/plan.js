// Pure scheduling logic for the odds-dispatch trigger. No network, no clock.
// It mirrors pipeline/football_pipeline/dispatch.py so the Worker fires at the
// same aims the pipeline plans for:
//   A at K-60, B at K-15, L at K_late-15 (close shots), and the fixed shots
//   Tue 14:07, Wed 16:07, Sat 16:07 UTC.
// Windows group kickoffs within 25 minutes of the first one (the anchor K).
// A window whose latest kickoff is more than 10 minutes after K gets an L shot.
// Shot keys use the pipeline's format: A:<K>, B:<K>, L:<K_late>,
// fixed:<season>:<week>:<tue|wed|sat>, with K as YYYY-MM-DDTHH:MM:SSZ.

export const MINUTE = 60_000;
export const HOUR = 60 * MINUTE;
export const DAY = 24 * HOUR;

export const WINDOW_GAP = 25 * MINUTE;
export const LATE_SPAN = 10 * MINUTE;
export const AIM_BEFORE = { A: 60 * MINUTE, B: 15 * MINUTE, L: 15 * MINUTE };
// The Worker re-checks D1 this long after each aim and re-dispatches once if
// the shot is missing and its window is still open. A's window closes at
// K-40, so its check is at K-50; B and L close at kickoff, so theirs is at
// K-10 (K_late-10). A fixed shot is due for 30 minutes; its check is at +15.
export const RECHECK_AFTER_AIM = { A: 10 * MINUTE, B: 5 * MINUTE, L: 5 * MINUTE, fixed: 15 * MINUTE };
export const A_CLOSES_BEFORE = 40 * MINUTE;
export const FIXED_DUE = 30 * MINUTE;
// Same as CLAIM_STALE_AFTER in dispatch.py: a claim older than this belongs
// to a run that died, and the shot counts as missing.
export const CLAIM_STALE = 15 * MINUTE;
// JS getUTCDay(): Sunday is 0. dispatch.py FIXED_SLOTS uses Monday = 0.
export const FIXED_SLOTS = [
  ["tue", 2, 14, 7],
  ["wed", 3, 16, 7],
  ["sat", 6, 16, 7],
];

/** UTC timestamp with second precision and a Z suffix, like format_ts(). */
export function formatTs(ms) {
  return new Date(ms).toISOString().slice(0, 19) + "Z";
}

// --- Kickoffs: nflverse gameday + gametime are America/New_York -------------

function nthSundayUtcDate(year, month, n) {
  // Day of month of the n-th Sunday (month is 0-based).
  const first = new Date(Date.UTC(year, month, 1)).getUTCDay();
  return 1 + ((7 - first) % 7) + 7 * (n - 1);
}

/** Offset of New York from UTC in minutes for a local wall time (-240 or -300).
 *  US rule since 2007: EDT from the second Sunday of March at 02:00 local to
 *  the first Sunday of November at 02:00 local. */
export function easternOffsetMinutes(year, month0, day, hour) {
  const start = nthSundayUtcDate(year, 2, 2);
  const end = nthSundayUtcDate(year, 10, 1);
  const key = month0 * 10000 + day * 100 + hour;
  const dstStart = 2 * 10000 + start * 100 + 2;
  const dstEnd = 10 * 10000 + end * 100 + 2;
  return key >= dstStart && key < dstEnd ? -240 : -300;
}

/** gameday "YYYY-MM-DD" + gametime "HH:MM[:SS]" (New York) -> epoch ms, or null. */
export function kickoffUtc(gameday, gametime) {
  const d = /^(\d{4})-(\d{2})-(\d{2})$/.exec((gameday || "").trim());
  const t = /^(\d{1,2}):(\d{2})(?::(\d{2}))?$/.exec((gametime || "").trim());
  if (!d || !t) return null;
  const [year, month, day] = [Number(d[1]), Number(d[2]) - 1, Number(d[3])];
  const [hour, minute] = [Number(t[1]), Number(t[2])];
  if (hour > 23 || minute > 59) return null;
  const offset = easternOffsetMinutes(year, month, day, hour);
  return Date.UTC(year, month, day, hour, minute) - offset * MINUTE;
}

// --- Schedule rows ----------------------------------------------------------

/** Parse nflverse games.csv rows (header line + body text) into games.
 *  Only rows whose gameday lies in [fromMs - 1 day, toMs + 1 day] are kept,
 *  so the Worker converts a few dozen rows, not the whole file. The columns
 *  used (game_id, season, week, gameday, gametime) come before any quoted
 *  field in nflverse's file, so a plain split is safe for them. */
export function parseScheduleRows(headerLine, body, fromMs, toMs) {
  const header = headerLine.trim().split(",");
  const col = (name) => header.indexOf(name);
  const idx = {
    game_id: col("game_id"),
    season: col("season"),
    week: col("week"),
    gameday: col("gameday"),
    gametime: col("gametime"),
  };
  for (const [name, value] of Object.entries(idx)) {
    if (value < 0) throw new Error("schedule is missing column " + name);
  }
  const last = Math.max(...Object.values(idx));
  const lo = new Date(fromMs - DAY).toISOString().slice(0, 10);
  const hi = new Date(toMs + DAY).toISOString().slice(0, 10);
  const games = [];
  for (const raw of body.split("\n")) {
    const line = raw.trim();
    if (!line || line.startsWith("game_id,")) continue;
    const fields = line.split(",", last + 1);
    if (fields.length <= last) continue;
    const gameday = fields[idx.gameday];
    if (gameday < lo || gameday > hi) continue;
    const kickoff = kickoffUtc(gameday, fields[idx.gametime]);
    if (kickoff === null) continue;
    const season = Number(fields[idx.season]);
    const week = Number(fields[idx.week]);
    if (!Number.isInteger(season) || !Number.isInteger(week)) continue;
    games.push({ gameId: fields[idx.game_id], season, week, kickoff });
  }
  return games;
}

// --- Windows and shots ------------------------------------------------------

/** Same grouping as dispatch.group_windows(). */
export function groupWindows(games) {
  const ordered = [...games].sort((a, b) => a.kickoff - b.kickoff || (a.gameId < b.gameId ? -1 : a.gameId > b.gameId ? 1 : 0));
  const windows = [];
  for (const game of ordered) {
    const current = windows[windows.length - 1];
    if (!current || game.kickoff - current.kickoff > WINDOW_GAP) {
      windows.push({ kickoff: game.kickoff, games: [game] });
    } else {
      current.games.push(game);
    }
  }
  return windows;
}

/** Same rule as dispatch._late_kickoff(). */
export function lateKickoff(window) {
  const latest = Math.max(...window.games.map((game) => game.kickoff));
  return latest - window.kickoff > LATE_SPAN ? latest : null;
}

function shot(key, kind, aim, closes) {
  return { key, kind, aim, recheck: aim + RECHECK_AFTER_AIM[kind], closes };
}

/** A, B (and L) for every window. */
export function closeShots(games) {
  const shots = [];
  for (const window of groupWindows(games)) {
    const stamp = formatTs(window.kickoff);
    shots.push(shot("A:" + stamp, "A", window.kickoff - AIM_BEFORE.A, window.kickoff - A_CLOSES_BEFORE));
    shots.push(shot("B:" + stamp, "B", window.kickoff - AIM_BEFORE.B, window.kickoff));
    const late = lateKickoff(window);
    if (late !== null) {
      shots.push(shot("L:" + formatTs(late), "L", late - AIM_BEFORE.L, late));
    }
  }
  return shots;
}

/** Fixed slots between fromMs and toMs (inclusive) that have a target week:
 *  the earliest (season, week) with a game after the slot, as in
 *  dispatch._target_week(). */
export function fixedShots(games, fromMs, toMs) {
  const shots = [];
  const firstDay = Date.UTC(new Date(fromMs).getUTCFullYear(), new Date(fromMs).getUTCMonth(), new Date(fromMs).getUTCDate());
  for (let day = firstDay; day <= toMs; day += DAY) {
    const weekday = new Date(day).getUTCDay();
    for (const [name, slotDay, hour, minute] of FIXED_SLOTS) {
      if (weekday !== slotDay) continue;
      const slot = day + hour * HOUR + minute * MINUTE;
      if (slot < fromMs || slot > toMs) continue;
      let target = null;
      for (const game of games) {
        if (game.kickoff <= slot) continue;
        if (!target || game.season < target.season || (game.season === target.season && game.week < target.week)) {
          target = { season: game.season, week: game.week };
        }
      }
      if (!target) continue;
      shots.push(shot("fixed:" + target.season + ":" + target.week + ":" + name, "fixed", slot, slot + FIXED_DUE));
    }
  }
  return shots;
}

/** Every shot whose aim or re-check could fall near tickMs. */
export function shotsAround(games, tickMs) {
  return [...closeShots(games), ...fixedShots(games, tickMs - DAY, tickMs + DAY)];
}

/** What this cron tick should do. A tick covers (tick - period, tick]: an aim
 *  or re-check time in that span belongs to this tick, so with a 5-minute
 *  cron an aim on a 5-minute mark fires at exactly that minute and any other
 *  aim fires at most 4 minutes late, never early.
 *   - primary: shots whose aim belongs to this tick (dispatch once).
 *   - recheck: shots whose re-check belongs to this tick and whose window is
 *     still open at the tick (check D1, re-dispatch once if missing). */
export function decideTick(shots, tickMs, periodMs) {
  const inTick = (t) => t > tickMs - periodMs && t <= tickMs;
  const primary = shots.filter((s) => inTick(s.aim));
  const recheck = shots.filter((s) => inTick(s.recheck) && tickMs < s.closes);
  return { primary, recheck };
}

/** Keys from the re-check list that D1 does not show as taken, skipped, or
 *  claimed by a live run. rows: [{shot_key, status, snapshot_ts}]. */
export function missingShots(recheck, rows, nowMs) {
  const cutoff = formatTs(nowMs - CLAIM_STALE);
  const present = new Set();
  for (const row of rows || []) {
    const status = String(row.status || "");
    if (status === "taken" || status === "skipped") {
      present.add(row.shot_key);
    } else if (status.startsWith("claim:") && String(row.snapshot_ts || "") >= cutoff) {
      present.add(row.shot_key);
    }
  }
  return recheck.filter((s) => !present.has(s.key));
}
