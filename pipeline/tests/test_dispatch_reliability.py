"""Odds-dispatch reliability: retries, per-window starters, the D1 claim guard,
and failing red on a missed close shot. No network: D1 is the SQLite fake and
the Odds API is the in-memory transport from test_dispatch."""

from __future__ import annotations

import io
import json
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from football_pipeline import __main__ as cli
from football_pipeline import d1 as d1_module
from football_pipeline import odds as odds_module
from football_pipeline.d1 import D1Client, ShotRecord
from football_pipeline.dispatch import (
    CLAIM_STALE_AFTER,
    group_windows,
    missed_shots,
    _late_kickoff,
)
from football_pipeline.nflv import load_games
from football_pipeline.odds import OddsClient
from football_pipeline.schema import PipelineError, format_ts
from tests.conftest import FIXTURES
from tests.fakes import SqliteD1
from tests.test_dispatch import (
    DISPATCH_YML,
    SENTINEL,
    _Clock,
    _cron_matches,
    _game,
    _Odds,
    _run,
)

UTC = timezone.utc
KICKOFF = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
STAMP = format_ts(KICKOFF)


def _workflow_cap() -> timedelta:
    text = DISPATCH_YML.read_text(encoding="utf-8")
    found = re.findall(r"dispatch --wait-max-minutes (\d+)", text)
    assert len(found) == 1
    return timedelta(minutes=int(found[0]))


def _starter_crons() -> list[str]:
    """Window-starter lines: every cron whose minute field is not a fallback."""
    text = DISPATCH_YML.read_text(encoding="utf-8")
    crons = re.findall(r'cron: "([^"]+)"', text)
    return [cron for cron in crons if cron.split()[0] not in {"7,37", "3,13,23,33,43,53"}]


def _starter_ticks(start: datetime, end: datetime) -> list[tuple[str, datetime]]:
    ticks: list[tuple[str, datetime]] = []
    crons = _starter_crons()
    cursor = start.replace(second=0, microsecond=0)
    while cursor <= end:
        for cron in crons:
            if _cron_matches(cron, cursor):
                ticks.append((cron, cursor))
        cursor += timedelta(minutes=1)
    return ticks


# --- 1. Bounded retry on timeouts and 5xx -------------------------------------


class _Response:
    def __init__(self, body: bytes, status: int = 200, headers: dict | None = None):
        self._body = body
        self.status = status
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _d1_ok() -> bytes:
    return json.dumps({"success": True, "result": [{"success": True, "results": [{"n": 1}]}]}).encode()


def _scripted(outcomes):
    """urlopen stand-in that plays outcomes in order and counts calls."""
    calls: list[str] = []

    def fake(request, timeout=30):
        calls.append(request.full_url)
        outcome = outcomes[len(calls) - 1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return fake, calls


def _http_error(code: int):
    return urllib.error.HTTPError("https://example.invalid/secret", code, "x", hdrs=None, fp=io.BytesIO(b""))


@pytest.fixture
def no_backoff(monkeypatch):
    naps: list[float] = []
    monkeypatch.setattr(d1_module, "_sleep", naps.append)
    monkeypatch.setattr(odds_module, "_sleep", naps.append)
    return naps


def test_d1_retries_a_read_timeout_then_succeeds(monkeypatch, no_backoff, capsys):
    fake, calls = _scripted([TimeoutError("The read operation timed out"), _Response(_d1_ok())])
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    rows = D1Client("acct-1", "db-1", "cf-token").query("SELECT 1 AS n", [])
    assert rows == [{"n": 1}]
    assert len(calls) == 2
    assert no_backoff == [2.0]
    out = capsys.readouterr().out
    assert "d1 retry 1/2 after timeout" in out
    assert "acct-1" not in out and "db-1" not in out and "cf-token" not in out


def test_d1_retries_5xx_and_url_timeouts_but_not_4xx(monkeypatch, no_backoff):
    fake, calls = _scripted([_http_error(503), urllib.error.URLError(TimeoutError()), _Response(_d1_ok())])
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert D1Client("a", "d", "t").query("SELECT 1 AS n", []) == [{"n": 1}]
    assert len(calls) == 3

    fake, calls = _scripted([_http_error(400), _Response(_d1_ok())])
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    with pytest.raises(PipelineError) as caught:
        D1Client("a", "d", "t").query("SELECT 1 AS n", [])
    assert str(caught.value) == "HTTP 400 from d1"
    assert len(calls) == 1


def test_d1_gives_up_after_three_tries_without_chaining_the_url(monkeypatch, no_backoff):
    fake, calls = _scripted([TimeoutError(), TimeoutError(), TimeoutError(), _Response(_d1_ok())])
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    with pytest.raises(PipelineError) as caught:
        D1Client("acct-1", "db-1", "cf-token").query("SELECT 1 AS n", [])
    assert str(caught.value) == "request timed out for d1"
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert len(calls) == 3
    assert no_backoff == [2.0, 5.0]


def test_odds_retries_timeout_and_5xx_but_not_4xx(monkeypatch, no_backoff, capsys):
    good = _Response(b"[]", headers={"x-requests-remaining": "480", "x-requests-used": "20", "x-requests-last": "2"})
    fake, calls = _scripted([TimeoutError(), _http_error(502), good])
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    payload, headers = OddsClient(SENTINEL).get_odds()
    assert payload == [] and headers["x-requests-remaining"] == "480"
    assert len(calls) == 3
    out = capsys.readouterr().out
    assert "odds retry 1/2 after timeout" in out
    assert "odds retry 2/2 after HTTP 502" in out
    assert SENTINEL not in out

    for code in (401, 422, 429):
        fake, calls = _scripted([_http_error(code), good])
        monkeypatch.setattr(urllib.request, "urlopen", fake)
        with pytest.raises(PipelineError) as caught:
            OddsClient(SENTINEL).get_events()
        assert str(caught.value) == f"HTTP {code} from events"
        assert len(calls) == 1

    fake, calls = _scripted([TimeoutError(), TimeoutError(), TimeoutError()])
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    with pytest.raises(PipelineError) as caught:
        OddsClient(SENTINEL).get_events()
    assert str(caught.value) == "request timed out for events"
    assert SENTINEL not in str(caught.value)
    assert caught.value.__context__ is None


class _FlakyShotsRead(SqliteD1):
    """D1 fake whose shots read fails with a 503 on chosen calls."""

    def __init__(self, fail_on: set[int]):
        super().__init__()
        self.fail_on = fail_on
        self.shot_reads = 0

    def __call__(self, method, url, headers, body):
        sql = json.loads(body.decode("utf-8"))["sql"]
        if sql.startswith("SELECT shot_key, kind, window_kickoff"):
            self.shot_reads += 1
            if self.shot_reads in self.fail_on:
                self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body})
                return 503, {}, b"{}"
        return super().__call__(method, url, headers, body)


def test_shot_keys_read_after_a_wake_is_retried(capsys):
    """Dec 8 MNF: the D1 read after a 26-minute sleep timed out and the run died."""
    game = _game("2026_14_PIT_JAX", KICKOFF, "JAX", "PIT", week=14)
    flaky = _FlakyShotsRead(fail_on={2, 3})
    d1 = D1Client("acct-1", "db-1", "cf-token", transport=flaky)
    clock = _Clock(KICKOFF - timedelta(minutes=104))
    code, transport, d1 = _run(
        [game], clock.now, 400, d1=d1, wait_max=_workflow_cap(), clock=clock, sleep=clock.sleep, fail_on_miss=True
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "shots read retry 1/2" in out and "shots read retry 2/2" in out
    assert [(row.shot_key, row.status) for row in d1.fetch_shots()] == [
        (f"A:{STAMP}", "taken"),
        (f"B:{STAMP}", "taken"),
    ]
    assert transport.calls.count("odds") == 2


# --- 2 and 4. One run per window, redundant starters, no double fetch ---------


def test_one_starter_tick_takes_a_at_k60_and_b_at_k15(capsys):
    game = _game("2026_14_ATL_CLE", KICKOFF, "CLE", "ATL", week=14)
    clock = _Clock(KICKOFF - timedelta(minutes=104))
    code, transport, d1 = _run(
        [game], clock.now, 400, wait_max=_workflow_cap(), clock=clock, sleep=clock.sleep, fail_on_miss=True
    )
    out = capsys.readouterr().out
    assert code == 0
    assert [(row.shot_key, row.snapshot_ts, row.status) for row in d1.fetch_shots()] == [
        (f"A:{STAMP}", format_ts(KICKOFF - timedelta(minutes=60)), "taken"),
        (f"B:{STAMP}", format_ts(KICKOFF - timedelta(minutes=15)), "taken"),
    ]
    assert transport.calls == ["events", "odds", "events", "odds"]
    assert out.count("x-requests-last=2") == 2
    assert "catch-up" not in out and "::error::" not in out


def test_duplicate_start_for_the_same_window_does_not_fetch_twice(capsys):
    """The K-89 and K-74 ticks queue behind the K-104 run; they must not fetch."""
    game = _game("2026_14_ATL_CLE", KICKOFF, "CLE", "ATL", week=14)
    cap = _workflow_cap()
    first = _Clock(KICKOFF - timedelta(minutes=104))
    code, transport, d1 = _run([game], first.now, 400, wait_max=cap, clock=first, sleep=first.sleep, fail_on_miss=True)
    assert code == 0
    assert transport.calls.count("odds") == 2
    before = list(transport.calls)
    for queued_at in (first.now, first.now + timedelta(minutes=1)):
        queued = _Clock(queued_at)
        code, transport, d1 = _run(
            [game], queued.now, 400, d1=d1, transport=transport, wait_max=cap,
            clock=queued, sleep=queued.sleep, fail_on_miss=True,
        )
        assert code == 0
        assert queued.naps == []
    assert transport.calls == before
    assert len(d1.fetch_shots()) == 2
    assert "::error::" not in capsys.readouterr().out


class _RacingD1(SqliteD1):
    """Another run's claim lands between this run's shots read and its claim."""

    def __call__(self, method, url, headers, body):
        sql = json.loads(body.decode("utf-8"))["sql"]
        if sql.startswith("INSERT OR IGNORE INTO shots") and not getattr(self, "raced", False):
            self.raced = True
            params = json.loads(body.decode("utf-8"))["params"]
            self.conn.execute(
                "INSERT INTO shots (shot_key, kind, window_kickoff, snapshot_ts, credits_remaining, status) "
                "VALUES (?, ?, ?, ?, NULL, 'claim:other-run')",
                [params[0], params[1], params[2], params[3]],
            )
            self.conn.commit()
        return super().__call__(method, url, headers, body)


def test_run_that_loses_the_claim_makes_no_odds_call(capsys):
    """Two runs wake at the same aim. The loser makes no /events or /odds call."""
    game = _game("2026_14_ATL_CLE", KICKOFF, "CLE", "ATL", week=14)
    aim = KICKOFF - timedelta(minutes=60)
    d1 = D1Client("acct-1", "db-1", "cf-token", transport=_RacingD1())
    code, transport, d1 = _run([game], aim, 400, d1=d1, claim_token="this-run", fail_on_miss=True)
    out = capsys.readouterr().out
    assert code == 0
    assert transport.calls == []
    assert f"already claimed A:{STAMP}" in out
    assert [(row.shot_key, row.status) for row in d1.fetch_shots()] == [(f"A:{STAMP}", "claim:other-run")]


def test_concurrent_claims_on_one_key_have_one_winner():
    fake = SqliteD1()
    d1 = D1Client("acct-1", "db-1", "cf-token", transport=fake)
    d1.apply_schema()
    now = KICKOFF - timedelta(minutes=60)
    args = dict(shot_key=f"A:{STAMP}", kind="A", window_kickoff=STAMP, claimed_at=format_ts(now),
                stale_before=format_ts(now - CLAIM_STALE_AFTER))
    results = [d1.claim_shot(token=f"run-{index}", **args) for index in range(4)]
    assert results == [True, False, False, False]
    # A taken row is never overwritten by a claim, even a much later one.
    d1.insert_shot(ShotRecord(f"A:{STAMP}", "A", STAMP, format_ts(now), 398, "taken"))
    later = now + timedelta(hours=1)
    assert not d1.claim_shot(
        shot_key=f"A:{STAMP}", kind="A", window_kickoff=STAMP, claimed_at=format_ts(later),
        token="late", stale_before=format_ts(later - CLAIM_STALE_AFTER),
    )
    assert d1.fetch_shots()[0].status == "taken"


def test_stale_claim_from_a_dead_run_is_taken_over(capsys):
    game = _game("2026_14_ATL_CLE", KICKOFF, "CLE", "ATL", week=14)
    fake = SqliteD1()
    d1 = D1Client("acct-1", "db-1", "cf-token", transport=fake)
    d1.apply_schema()
    dead_at = KICKOFF - timedelta(minutes=60)
    assert d1.claim_shot(
        shot_key=f"A:{STAMP}", kind="A", window_kickoff=STAMP, claimed_at=format_ts(dead_at),
        token="dead-run", stale_before=format_ts(dead_at - CLAIM_STALE_AFTER),
    )
    later = dead_at + CLAIM_STALE_AFTER + timedelta(minutes=1)
    code, transport, d1 = _run([game], later, 400, d1=d1, claim_token="rescue")
    assert code == 0
    assert transport.calls == ["events", "odds"]
    assert [(row.shot_key, row.status) for row in d1.fetch_shots()] == [(f"A:{STAMP}", "taken")]


def test_failed_shot_releases_its_claim_so_a_later_run_can_take_it(capsys):
    game = _game("2026_14_ATL_CLE", KICKOFF, "CLE", "ATL", week=14)
    now = KICKOFF - timedelta(minutes=60)

    class _Down(_Odds):
        def __call__(self, endpoint, path, params):
            self.calls.append(endpoint)
            return 500, {}, b"{}"

    down = _Down([game], 400, -110)
    with pytest.raises(PipelineError):
        _run([game], now, 400, transport=down)
    fake = SqliteD1()
    d1 = D1Client("acct-1", "db-1", "cf-token", transport=fake)
    with pytest.raises(PipelineError):
        _run([game], now, 400, d1=d1, transport=down)
    assert d1.fetch_shots() == []
    code, transport, d1 = _run([game], now + timedelta(minutes=1), 400, d1=d1)
    assert code == 0
    assert transport.calls == ["events", "odds"]
    assert [row.status for row in d1.fetch_shots()] == ["taken"]


def _close_windows(weeks: range):
    games, _source = load_games(fixture=FIXTURES / "schedules_2026_reg.csv")
    chosen = [game for game in games if game.season == 2026 and game.week in weeks]
    return chosen, group_windows(chosen)


def test_every_remaining_window_has_two_redundant_starter_ticks():
    """Weeks 14-18 (repo fixture): each window gets >= 2 starter ticks, all in one
    cron line (one concurrency group), each early enough to wait for A at K-60
    and late enough that the cap still reaches the last aim (B, or L)."""
    cap = _workflow_cap()
    _games, windows = _close_windows(range(14, 19))
    assert len(windows) >= 25
    for window in windows:
        late = _late_kickoff(window)
        last_aim = (late or window.kickoff) - timedelta(minutes=15)
        earliest = last_aim - cap
        latest = window.kickoff - timedelta(minutes=60)
        ticks = [(cron, tick) for cron, tick in _starter_ticks(earliest, latest)]
        assert len(ticks) >= 2, (window.kickoff, ticks)
        assert len({cron for cron, _tick in ticks}) == 1, (window.kickoff, ticks)


@pytest.mark.parametrize("which", [0, 1, 2])
def test_any_single_starter_tick_takes_every_close_shot_on_aim(which, capsys):
    """Drop all but one starter tick per window. That one run alone takes A at
    K-60, B at K-15 and L at K_late-15, inside the 5-75 minute close window."""
    cap = _workflow_cap()
    games, windows = _close_windows(range(14, 19))
    for window in windows:
        late = _late_kickoff(window)
        last_aim = (late or window.kickoff) - timedelta(minutes=15)
        ticks = _starter_ticks(last_aim - cap, window.kickoff - timedelta(minutes=60))
        cron, tick = ticks[min(which, len(ticks) - 1)]
        clock = _Clock(tick)
        code, transport, d1 = _run(
            list(window.games), tick, 400, wait_max=cap, clock=clock, sleep=clock.sleep, fail_on_miss=True
        )
        assert code == 0, (window.kickoff, cron, tick)
        taken = {row.kind: row.snapshot_ts for row in d1.fetch_shots() if row.status == "taken"}
        expected = {
            "A": format_ts(window.kickoff - timedelta(minutes=60)),
            "B": format_ts(window.kickoff - timedelta(minutes=15)),
        }
        if late is not None:
            expected["L"] = format_ts(late - timedelta(minutes=15))
        assert taken == expected, (window.kickoff, cron, tick)
        assert transport.calls.count("odds") == len(expected)
    out = capsys.readouterr().out
    assert "catch-up" not in out and "::error::" not in out


def test_week_14_uses_about_28_credits_however_many_runs_start():
    """Replay every cron tick of Week 14, starter and fallback, each run waiting
    under the workflow cap. Runs overlap freely; the D1 claim lets each shot
    key fetch once. Credits = 2 per /odds call."""
    cap = _workflow_cap()
    games, _windows = _close_windows(range(14, 15))
    text = DISPATCH_YML.read_text(encoding="utf-8")
    crons = re.findall(r'cron: "([^"]+)"', text)
    start = datetime(2026, 12, 8, 0, 0, tzinfo=UTC)
    end = datetime(2026, 12, 15, 3, 59, tzinfo=UTC)
    fires: list[datetime] = []
    cursor = start
    while cursor <= end:
        if any(_cron_matches(cron, cursor) for cron in crons):
            fires.append(cursor)
        cursor += timedelta(minutes=1)
    transport = _Odds(games, 5000, -110)
    d1 = None
    for fire in fires:
        clock = _Clock(fire)
        code, transport, d1 = _run(
            games, fire, 5000, d1=d1, transport=transport, wait_max=cap,
            clock=clock, sleep=clock.sleep, fail_on_miss=True,
        )
        assert code == 0, fire
    taken = sorted(row.shot_key for row in d1.fetch_shots() if row.status == "taken")
    odds_calls = transport.calls.count("odds")
    # 5 windows x (A, B) + one L for the 21:05/21:25 window + Tue/Wed/Sat fixed
    # = 14 shots = 28 credits.
    assert sum(key.startswith(("A:", "B:")) for key in taken) == 10
    assert sum(key.startswith("L:") for key in taken) == 1
    assert sum(key.startswith("fixed:") for key in taken) == 3
    assert len(taken) == 14
    assert odds_calls == 14
    assert 2 * odds_calls == 28
    for row in d1.fetch_shots():
        if row.kind in {"A", "B"}:
            before = {"A": 60, "B": 15}[row.kind]
            kickoff = datetime.fromisoformat(row.window_kickoff.replace("Z", "+00:00"))
            assert row.snapshot_ts == format_ts(kickoff - timedelta(minutes=before)), row


# --- 3. A missed shot fails the run --------------------------------------------


def test_missed_shot_fails_the_run_red_once(capsys, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    game = _game("2026_14_PIT_JAX", KICKOFF, "JAX", "PIT", week=14)
    code, transport, d1 = _run([game], KICKOFF + timedelta(minutes=1), 400, fail_on_miss=True)
    out = capsys.readouterr().out
    assert code == 1
    assert transport.calls == []
    assert f"::error::missed close shot A:{STAMP}" in out
    assert f"::error::missed close shot B:{STAMP}" in out
    assert f"missed close shot B:{STAMP}" in (tmp_path / "summary.md").read_text(encoding="utf-8")
    code, transport, d1 = _run([game], KICKOFF + timedelta(hours=2), 400, d1=d1, transport=transport, fail_on_miss=True)
    assert code == 0
    assert "::error::" not in capsys.readouterr().out
    assert missed_shots([game], d1.fetch_shots(), KICKOFF + timedelta(hours=3)) == []


def test_window_run_that_starts_too_late_for_a_fails_after_taking_b(capsys):
    game = _game("2026_14_PIT_JAX", KICKOFF, "JAX", "PIT", week=14)
    clock = _Clock(KICKOFF - timedelta(minutes=30))
    code, transport, d1 = _run(
        [game], clock.now, 400, wait_max=_workflow_cap(), clock=clock, sleep=clock.sleep, fail_on_miss=True
    )
    out = capsys.readouterr().out
    assert code == 1
    assert [(row.shot_key, row.status) for row in d1.fetch_shots() if row.kind != "miss"] == [(f"B:{STAMP}", "taken")]
    assert f"::error::missed close shot A:{STAMP}" in out
    assert f"missed close shot B:{STAMP}" not in out


def test_budget_skip_is_not_a_miss_and_old_windows_are_ignored(capsys):
    game = _game("2026_14_PIT_JAX", KICKOFF, "JAX", "PIT", week=14)
    code, _transport, d1 = _run([game], KICKOFF - timedelta(minutes=60), 49, fail_on_miss=True)
    assert code == 0
    code, _transport, d1 = _run([game], KICKOFF - timedelta(minutes=15), 49, d1=d1, fail_on_miss=True)
    assert code == 0
    code, _transport, d1 = _run([game], KICKOFF + timedelta(minutes=5), 49, d1=d1, fail_on_miss=True)
    assert code == 0
    assert {row.kind: row.status for row in d1.fetch_shots()} == {"A": "skipped", "B": "taken"}
    old = _game("2026_13_DAL_SEA", datetime(2026, 12, 8, 1, 15, tzinfo=UTC), "SEA", "DAL", week=13)
    code, transport, _d1 = _run([old], datetime(2026, 12, 9, 20, 0, tzinfo=UTC), 400, fail_on_miss=True)
    assert code == 0
    assert transport.calls == []
    assert "::error::" not in capsys.readouterr().out


def test_cli_dispatch_fails_on_miss_but_dry_run_does_not(monkeypatch):
    seen: list[dict] = []

    def fake_run_dispatch(**kwargs):
        seen.append(kwargs)
        return 0

    monkeypatch.setenv("ODDS_API_KEY", SENTINEL)
    monkeypatch.setenv("CF_API_TOKEN", "cf-token")
    monkeypatch.setenv("CF_ACCOUNT_ID", "acct-1")
    monkeypatch.setenv("D1_DATABASE_ID", "db-1")
    monkeypatch.setattr(cli, "run_dispatch", fake_run_dispatch)
    schedules = str(FIXTURES / "schedules_2026_reg.csv")
    assert cli.main(["dispatch", "--schedules", schedules, "--now", "2026-12-13T16:16:00Z", "--wait-max-minutes", "110"]) == 0
    assert cli.main(["dispatch", "--schedules", schedules, "--now", "2026-12-13T16:16:00Z", "--dry-run"]) == 0
    assert seen[0]["fail_on_miss"] is True
    assert seen[0]["wait_max"] == timedelta(minutes=110)
    assert seen[1]["fail_on_miss"] is False
    assert seen[1]["dry_run"] is True
