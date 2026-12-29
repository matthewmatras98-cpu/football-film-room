"""Cloudflare Worker trigger (worker/): aim_only runs, the shared shot table,
and credits when Worker runs and GitHub cron runs overlap. No network: D1 is
the SQLite fake and the Odds API is the in-memory transport from test_dispatch.

worker/test/fixtures/shots-2026-w14-w18.json is the contract between the
Worker and this pipeline: every A/B/L/fixed shot key in Weeks 14-18 with its
aim, the Worker's re-check time, and when its window closes. This file checks
the JSON against dispatch.py; worker/test/plan.test.js checks it against the
Worker's JavaScript.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from football_pipeline import __main__ as cli
from football_pipeline.dispatch import (
    A_CLOSES_BEFORE,
    AIM_EARLY,
    CLOSE_AIM_BEFORE,
    FIXED_DUE,
    FIXED_SLOTS,
    _late_kickoff,
    _target_week,
    group_windows,
)
from football_pipeline.nflv import load_games
from football_pipeline.schema import PipelineError, format_ts
from tests.conftest import FIXTURES
from tests.test_dispatch import DISPATCH_YML, SENTINEL, _Clock, _cron_matches, _game, _run

UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[2]
SHOTS_JSON = ROOT / "worker" / "test" / "fixtures" / "shots-2026-w14-w18.json"
WRANGLER = ROOT / "worker" / "wrangler.toml"
# Worker re-check offsets after each aim (worker/src/plan.js RECHECK_AFTER_AIM).
RECHECK_AFTER_AIM = {
    "A": timedelta(minutes=10),
    "B": timedelta(minutes=5),
    "L": timedelta(minutes=5),
    "fixed": timedelta(minutes=15),
}
FIXED_FROM = datetime(2026, 12, 8, 0, 0, tzinfo=UTC)
FIXED_TO = datetime(2027, 1, 11, 23, 59, tzinfo=UTC)
# Runner start latency after a workflow_dispatch: assume one minute.
LATENCY = timedelta(minutes=1)


def _weeks_14_18():
    games, _source = load_games(fixture=FIXTURES / "schedules_2026_reg.csv")
    return [game for game in games if game.season == 2026 and 14 <= game.week <= 18]


def _entry(key: str, kind: str, aim: datetime, closes: datetime) -> dict:
    return {
        "key": key,
        "kind": kind,
        "aim": format_ts(aim),
        "recheck": format_ts(aim + RECHECK_AFTER_AIM[kind]),
        "closes": format_ts(closes),
    }


def _expected_shots(games) -> list[dict]:
    shots: list[dict] = []
    for window in group_windows(games):
        stamp = format_ts(window.kickoff)
        shots.append(_entry(f"A:{stamp}", "A", window.kickoff - CLOSE_AIM_BEFORE["A"], window.kickoff - A_CLOSES_BEFORE))
        shots.append(_entry(f"B:{stamp}", "B", window.kickoff - CLOSE_AIM_BEFORE["B"], window.kickoff))
        late = _late_kickoff(window)
        if late is not None:
            shots.append(_entry(f"L:{format_ts(late)}", "L", late - CLOSE_AIM_BEFORE["L"], late))
    day = FIXED_FROM.date()
    while day <= FIXED_TO.date():
        for name, weekday, hour, minute in FIXED_SLOTS:
            if day.weekday() != weekday:
                continue
            slot = datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)
            target = _target_week(games, slot)
            if target is None:
                continue
            season, week = target
            shots.append(_entry(f"fixed:{season}:{week}:{name}", "fixed", slot, slot + FIXED_DUE))
        day += timedelta(days=1)
    return shots


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_worker_shot_table_matches_the_pipeline_planner():
    expected = _expected_shots(_weeks_14_18())
    stored = json.loads(SHOTS_JSON.read_text(encoding="utf-8"))
    assert stored["source"] == "pipeline/tests/fixtures/schedules_2026_reg.csv"
    assert stored["fixed_from"] == format_ts(FIXED_FROM)
    assert stored["fixed_to"] == format_ts(FIXED_TO)
    assert stored["shots"] == expected
    kinds = [shot["kind"] for shot in expected]
    assert kinds.count("A") == kinds.count("B") >= 25
    assert kinds.count("L") >= 1 and kinds.count("fixed") >= 12


def test_every_worker_recheck_lands_inside_the_open_window():
    """The re-check (and a run that starts a few minutes after it) is still
    inside the shot's window: A closes at K-40, B and L at kickoff."""
    for shot in json.loads(SHOTS_JSON.read_text(encoding="utf-8"))["shots"]:
        aim, recheck, closes = _ts(shot["aim"]), _ts(shot["recheck"]), _ts(shot["closes"])
        assert aim < recheck, shot
        assert closes - recheck >= timedelta(minutes=10), shot


def test_wrangler_cron_matches_the_tick_and_has_no_real_ids():
    text = WRANGLER.read_text(encoding="utf-8")
    assert re.search(r'^crons = \["\*/5 \* \* \* \*"\]$', text, re.M)
    assert re.search(r'^TICK_MINUTES = "5"$', text, re.M)
    assert 'WORKFLOW_FILE = "odds-dispatch.yml"' in text
    assert 'GITHUB_REF = "main"' in text
    assert 'database_id = "REPLACE_WITH_D1_DATABASE_ID"' in text
    assert 'database_name = "REPLACE_WITH_D1_DATABASE_NAME"' in text
    assert "GITHUB_TOKEN =" not in text


def _aim_run(games, now, d1=None, transport=None, remaining=5000):
    return _run(games, now, remaining, d1=d1, transport=transport, fail_on_miss=True, aim_only=True)


KICKOFF = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
STAMP = format_ts(KICKOFF)


def test_aim_only_holds_a_until_its_aim_and_never_waits(capsys):
    game = _game("2026_14_ATL_CLE", KICKOFF, "CLE", "ATL", week=14)
    code, transport, d1 = _aim_run([game], KICKOFF - timedelta(minutes=70))
    out = capsys.readouterr().out
    assert code == 0
    assert transport.calls == []
    assert f"hold A:{STAMP} until its aim" in out
    code, transport, d1 = _aim_run([game], KICKOFF - timedelta(minutes=60) + LATENCY, d1=d1, transport=transport)
    assert code == 0
    assert transport.calls == ["events", "odds"]
    assert [(row.shot_key, row.status) for row in d1.fetch_shots()] == [(f"A:{STAMP}", "taken")]


def test_aim_only_takes_a_close_shot_up_to_two_minutes_early():
    game = _game("2026_14_ATL_CLE", KICKOFF, "CLE", "ATL", week=14)
    code, transport, _d1 = _aim_run([game], KICKOFF - timedelta(minutes=60) - AIM_EARLY)
    assert code == 0 and transport.calls == ["events", "odds"]
    code, transport, _d1 = _aim_run([game], KICKOFF - timedelta(minutes=60) - AIM_EARLY - timedelta(seconds=1))
    assert code == 0 and transport.calls == []


def test_aim_only_run_at_b_aim_holds_l_for_its_own_aim(capsys):
    """Split window 21:05 + 21:25: at B's aim (20:50) L is already inside its
    window. An unfiltered run would take L 35 minutes early; aim_only holds it
    for the Worker's dispatch at K_late-15 (21:10)."""
    early = datetime(2026, 12, 13, 21, 5, tzinfo=UTC)
    late = datetime(2026, 12, 13, 21, 25, tzinfo=UTC)
    games = [_game("2026_14_LAC_LV", early, "LV", "LAC", week=14), _game("2026_14_LA_SF", late, "SF", "LA", week=14)]
    _code, transport, d1 = _aim_run(games, early - timedelta(minutes=60) + LATENCY)
    code, transport, d1 = _aim_run(games, early - timedelta(minutes=15) + LATENCY, d1=d1, transport=transport)
    out = capsys.readouterr().out
    assert code == 0
    assert f"hold L:{format_ts(late)} until its aim" in out
    code, transport, d1 = _aim_run(games, late - timedelta(minutes=15) + LATENCY, d1=d1, transport=transport)
    assert code == 0
    rows = {row.shot_key: row.snapshot_ts for row in d1.fetch_shots()}
    assert rows == {
        f"A:{format_ts(early)}": format_ts(early - timedelta(minutes=59)),
        f"B:{format_ts(early)}": format_ts(early - timedelta(minutes=14)),
        f"L:{format_ts(late)}": format_ts(late - timedelta(minutes=14)),
    }
    assert transport.calls.count("odds") == 3


def test_aim_only_takes_a_due_fixed_shot():
    tuesday = datetime(2026, 12, 15, 14, 10, tzinfo=UTC)
    game = _game("2026_15_SF_LAC", datetime(2026, 12, 18, 1, 15, tzinfo=UTC), "LAC", "SF", week=15)
    code, transport, d1 = _aim_run([game], tuesday)
    assert code == 0
    assert transport.calls == ["events", "odds"]
    assert [row.shot_key for row in d1.fetch_shots()] == ["fixed:2026:15:tue"]


def test_aim_only_and_wait_cap_are_exclusive():
    game = _game("2026_14_ATL_CLE", KICKOFF, "CLE", "ATL", week=14)
    with pytest.raises(PipelineError):
        _run([game], KICKOFF - timedelta(minutes=60), 400, wait_max=timedelta(minutes=110), aim_only=True)


def _worker_runs(shots: list[dict], *, primary: bool, recheck: bool) -> list[datetime]:
    starts: list[datetime] = []
    for shot in shots:
        if primary:
            starts.append(_ts(shot["aim"]) + LATENCY)
        if recheck:
            starts.append(_ts(shot["recheck"]) + LATENCY)
    return sorted(set(starts))


def _cron_fires(start: datetime, end: datetime) -> list[datetime]:
    crons = re.findall(r'cron: "([^"]+)"', DISPATCH_YML.read_text(encoding="utf-8"))
    fires: list[datetime] = []
    cursor = start
    while cursor <= end:
        if any(_cron_matches(cron, cursor) for cron in crons):
            fires.append(cursor)
        cursor += timedelta(minutes=1)
    return fires


def _replay_week_14(*, primary: bool, recheck: bool, cron: bool):
    games = [game for game in _weeks_14_18() if game.week == 14]
    start = datetime(2026, 12, 8, 0, 0, tzinfo=UTC)
    end = datetime(2026, 12, 15, 3, 59, tzinfo=UTC)
    shots = [
        shot for shot in json.loads(SHOTS_JSON.read_text(encoding="utf-8"))["shots"]
        if start <= _ts(shot["aim"]) <= end
    ]
    runs = [(moment, "worker") for moment in _worker_runs(shots, primary=primary, recheck=recheck)]
    if cron:
        runs += [(moment, "cron") for moment in _cron_fires(start, end)]
    transport = None
    d1 = None
    for moment, kind in sorted(runs):
        if kind == "worker":
            code, transport, d1 = _aim_run(games, moment, d1=d1, transport=transport)
        else:
            clock = _Clock(moment)
            code, transport, d1 = _run(
                games, moment, 5000, d1=d1, transport=transport, wait_max=timedelta(minutes=110),
                clock=clock, sleep=clock.sleep, fail_on_miss=True,
            )
        assert code == 0, (moment, kind)
    return shots, transport, d1


@pytest.mark.parametrize(
    ("primary", "recheck", "cron"),
    [
        (True, True, True),  # every trigger lands
        (True, True, False),  # GitHub cron drops every tick
        (False, True, False),  # the Worker's aim ticks are dropped too; re-checks only
    ],
)
def test_week_14_stays_at_28_credits_with_worker_and_cron_runs(primary, recheck, cron, capsys):
    """Worker dispatches at each aim and re-check, plus every GitHub cron tick,
    all overlapping. Each shot key fetches once: 14 /odds calls, 28 credits."""
    shots, transport, d1 = _replay_week_14(primary=primary, recheck=recheck, cron=cron)
    taken = {row.shot_key: row for row in d1.fetch_shots() if row.status == "taken"}
    assert sorted(taken) == sorted(shot["key"] for shot in shots)
    assert len(taken) == 14
    assert transport.calls.count("odds") == 14
    assert "::error::" not in capsys.readouterr().out
    for shot in shots:
        at = _ts(taken[shot["key"]].snapshot_ts)
        if primary:
            # Cron runs take it on the aim; Worker runs one minute after.
            assert _ts(shot["aim"]) <= at <= _ts(shot["aim"]) + LATENCY, shot
        else:
            # Taken by the re-check run, still inside the open window.
            assert at == _ts(shot["recheck"]) + LATENCY, shot
            assert at < _ts(shot["closes"]), shot


def test_worker_redispatch_after_a_taken_shot_spends_nothing():
    games = [_game("2026_14_ATL_CLE", KICKOFF, "CLE", "ATL", week=14)]
    _code, transport, d1 = _aim_run(games, KICKOFF - timedelta(minutes=59))
    for minutes in (50, 49, 14, 9):
        code, transport, d1 = _aim_run(games, KICKOFF - timedelta(minutes=minutes), d1=d1, transport=transport)
        assert code == 0
    assert transport.calls.count("odds") == 2
    assert sorted(row.shot_key for row in d1.fetch_shots()) == [f"A:{STAMP}", f"B:{STAMP}"]


def test_cli_passes_aim_only_and_rejects_it_with_a_wait_cap(monkeypatch):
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
    assert cli.main(["dispatch", "--schedules", schedules, "--now", "2026-12-13T17:01:00Z", "--aim-only"]) == 0
    assert seen[-1]["aim_only"] is True
    assert seen[-1]["wait_max"] is None
    assert seen[-1]["fail_on_miss"] is True
    assert cli.main(["dispatch", "--schedules", schedules, "--now", "2026-12-13T17:01:00Z"]) == 0
    assert seen[-1]["aim_only"] is False
    before = len(seen)
    code = cli.main(["dispatch", "--schedules", schedules, "--aim-only", "--wait-max-minutes", "110"])
    assert code != 0
    assert len(seen) == before


def test_workflow_takes_worker_inputs_and_keeps_the_cron_backup():
    text = DISPATCH_YML.read_text(encoding="utf-8")
    on_block = text.split("\npermissions:", 1)[0]
    for name in ("dry_run:", "aim_only:", "aim:", "trigger:"):
        assert f"      {name}" in on_block
    assert "group: odds-dispatch-${{ github.event.schedule || inputs.aim || github.event_name }}" in text
    assert "cancel-in-progress: false" in text
    assert text.count("dispatch --aim-only") == 1
    assert text.count("--wait-max-minutes 110") == 1
    for line in text.splitlines():
        if "--aim-only" in line:
            assert "--wait-max-minutes" not in line and "--dry-run" not in line
    # The dry-run branch still comes first, then schedule, then aim_only.
    body = text.split("set -euo pipefail", 1)[1]
    assert body.index("--dry-run") < body.index("--wait-max-minutes 110") < body.index("--aim-only")
    # Free-text inputs never reach the shell script.
    for line in body.splitlines():
        assert "inputs.aim }}" not in line and "inputs.trigger" not in line
    assert len(re.findall(r'cron: "', text)) == 26
    for expr in ("${{ secrets.CF_ACCOUNT_ID }}", "${{ secrets.D1_DATABASE_ID }}"):
        assert expr in text
