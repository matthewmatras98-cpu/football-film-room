// Kickoff times from nflverse's public schedule (nflverse/nfldata games.csv,
// the same data the pipeline reads; credit: nflverse). The file is about
// 2 MB, so the Worker reads only the header and the last 256 KB with HTTP
// Range requests (the current season sits at the end), and keeps the parsed
// games in memory for 30 minutes.

import { DAY, MINUTE, parseScheduleRows } from "./plan.js";

export const DEFAULT_SCHEDULE_URL = "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv";
const HEAD_BYTES = 4096;
export const TAIL_BYTES = 262144;
export const CACHE_MS = 30 * MINUTE;
const UA = "football-film-room-odds-trigger (Cloudflare Worker)";

let cache = null;

export function clearScheduleCache() {
  cache = null;
}

/** Games with a kickoff from 2 days before to 8 days after nowMs. */
export async function loadGames({ env, nowMs, fetchFn = fetch }) {
  if (cache && nowMs - cache.at >= 0 && nowMs - cache.at < CACHE_MS) return cache.games;
  const url = (env && env.SCHEDULE_URL) || DEFAULT_SCHEDULE_URL;
  const head = await fetchFn(url, { headers: { Range: "bytes=0-" + (HEAD_BYTES - 1), "User-Agent": UA } });
  let headerLine;
  let body;
  if (head.status === 200) {
    // The server ignored Range and sent the whole file.
    const text = await head.text();
    const cut = text.indexOf("\n");
    headerLine = text.slice(0, cut);
    body = text.slice(cut + 1);
  } else if (head.status === 206) {
    const text = await head.text();
    const cut = text.indexOf("\n");
    if (cut < 0) throw new Error("schedule header line is longer than " + HEAD_BYTES + " bytes");
    headerLine = text.slice(0, cut);
    const total = Number((/\/(\d+)\s*$/.exec(head.headers.get("content-range") || "") || [])[1]);
    if (!Number.isFinite(total) || total <= 0) throw new Error("schedule range response has no total size");
    const start = Math.max(0, total - TAIL_BYTES);
    const tail = await fetchFn(url, { headers: { Range: "bytes=" + start + "-" + (total - 1), "User-Agent": UA } });
    if (tail.status !== 206 && tail.status !== 200) throw new Error("schedule tail HTTP " + tail.status);
    const tailText = await tail.text();
    // Drop the partial first line unless the range starts at byte 0.
    body = start === 0 || tail.status === 200 ? tailText : tailText.slice(tailText.indexOf("\n") + 1);
  } else {
    throw new Error("schedule HTTP " + head.status);
  }
  const games = parseScheduleRows(headerLine, body, nowMs - 2 * DAY, nowMs + 8 * DAY);
  cache = { at: nowMs, games };
  return games;
}
