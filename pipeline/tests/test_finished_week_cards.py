"""Finished-week cards end on the stored close. Open-week cards do not.

The close is the last pre-kick snapshot in the [5, 75] minute window when
that point has at least three books. A thin window or a missed window keeps
the last pre-kick point. Post-kick snapshots never land on a finished card.
Nothing in this path calls the Odds API.
"""

from __future__ import annotations

import csv
import inspect
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from football_pipeline.cards import apply_stored_close, parse_card_week, write_cards
from football_pipeline.nflv import kickoff_utc_from_parts
from football_pipeline.odds import OddsClient
from football_pipeline.schema import format_ts, parse_ts
from tests.conftest import run_cli
from tests.test_cards import AS_OF, CARDS, _copy_tree

ROOT = Path(__file__).resolve().parents[2]
UTC = timezone.utc
GOLDEN = ROOT / "tests" / "fixtures" / "generated-cards"
WEEK3 = (
    "2099_03_CHI_DET.json",
    "2099_03_KC_DEN.json",
    "2099_03_MIN_GB.json",
    "2099_03_TEN_HOU.json",
)


def test_stored_close_ends_history_and_drops_later_snapshots():
    kick = datetime(2099, 9, 14, 17, 0, tzinfo=UTC)
    history = [
        _point(kick - timedelta(days=2), -7, 6),
        _point(kick - timedelta(minutes=60), -7, 9),
        _point(kick - timedelta(minutes=15), -6.5, 9),
        _point(kick - timedelta(minutes=2), -1, 9),
        _point(kick + timedelta(minutes=10), 15, 9),
    ]
    opened, latest, kept = apply_stored_close(history, kick)
    assert [point["ts"] for point in kept] == [
        format_ts(kick - timedelta(days=2)),
        format_ts(kick - timedelta(minutes=60)),
        format_ts(kick - timedelta(minutes=15)),
    ]
    assert opened == kept[0]
    assert latest == kept[-1]
    assert latest["home_spread"] == -6.5
    assert latest["total"] == 41.5
    assert latest["n_books"] == 9
    assert "close" not in latest


def test_window_edges_qualify_and_a_thin_window_does_not():
    kick = datetime(2099, 9, 14, 17, 0, tzinfo=UTC)
    at_five = apply_stored_close(
        [
            _point(kick - timedelta(minutes=75), -8, 9),
            _point(kick - timedelta(minutes=5), -6, 9),
            _point(kick - timedelta(minutes=4), -1, 9),
        ],
        kick,
    )
    assert at_five[1]["home_spread"] == -6
    assert at_five[1]["ts"] == format_ts(kick - timedelta(minutes=5))

    at_seventy_five = apply_stored_close(
        [
            _point(kick - timedelta(minutes=76), -1, 9),
            _point(kick - timedelta(minutes=75), -6, 3),
        ],
        kick,
    )
    assert at_seventy_five[1]["home_spread"] == -6
    assert at_seventy_five[1]["n_books"] == 3

    just_outside = apply_stored_close(
        [_point(kick - timedelta(minutes=75, seconds=1), -4, 9)],
        kick,
    )
    assert just_outside[1]["home_spread"] == -4

    thin = apply_stored_close(
        [
            _point(kick - timedelta(days=1), -3, 9),
            _point(kick - timedelta(minutes=20), -2.5, 2),
            _point(kick - timedelta(minutes=3), -1, 9),
            _point(kick + timedelta(minutes=5), 20, 9),
        ],
        kick,
    )
    assert [point["home_spread"] for point in thin[2]] == [-3, -2.5, -1]
    assert thin[1]["home_spread"] == -1
    assert thin[1]["n_books"] == 9

    missed = apply_stored_close(
        [
            _point(kick - timedelta(minutes=90), 4, 9),
            _point(kick + timedelta(minutes=1), 12, 9),
        ],
        kick,
    )
    assert missed[1]["home_spread"] == 4
    assert len(missed[2]) == 1

    only_post = apply_stored_close([_point(kick + timedelta(minutes=1), 12, 9)], kick)
    assert only_post == (None, None, [])


def test_finished_week_shows_the_close_and_the_open_week_does_not(tmp_path: Path):
    root, fixtures = _repo(tmp_path)
    finished = kickoff_utc_from_parts("2099-09-14", "13:00")
    upcoming = kickoff_utc_from_parts("2099-09-21", "13:00")
    assert finished is not None and upcoming is not None
    _write_lines(
        fixtures / "lines" / "2099_w02.csv",
        [
            # CHI @ DET has a final score. The 15-minute snapshot is the close.
            _row(finished - timedelta(days=2), "2099_02_CHI_DET", "spread", -7, 6),
            _row(finished - timedelta(days=2), "2099_02_CHI_DET", "total", 44, 6),
            _row(finished - timedelta(minutes=15), "2099_02_CHI_DET", "spread", -6.5, 9),
            _row(finished - timedelta(minutes=15), "2099_02_CHI_DET", "total", 41.5, 9),
            _row(finished - timedelta(minutes=2), "2099_02_CHI_DET", "spread", -1, 9),
            _row(finished - timedelta(minutes=2), "2099_02_CHI_DET", "total", 50, 9),
            _row(finished + timedelta(minutes=10), "2099_02_CHI_DET", "spread", 15, 9),
            _row(finished + timedelta(minutes=10), "2099_02_CHI_DET", "total", 60, 9),
            # TEN @ HOU is finished and the window snapshot is thin.
            _row(finished - timedelta(days=1), "2099_02_TEN_HOU", "spread", -3, 9),
            _row(finished - timedelta(days=1), "2099_02_TEN_HOU", "total", 47, 9),
            _row(finished - timedelta(minutes=20), "2099_02_TEN_HOU", "spread", -2.5, 2),
            _row(finished - timedelta(minutes=20), "2099_02_TEN_HOU", "total", 46, 2),
            _row(finished + timedelta(minutes=5), "2099_02_TEN_HOU", "spread", 20, 9),
            _row(finished + timedelta(minutes=5), "2099_02_TEN_HOU", "total", 70, 9),
        ],
    )
    # Week 3 has no final score. A later snapshot stays on the card.
    _append_w03(
        fixtures / "lines" / "2099_w03.csv",
        [
            _row(upcoming - timedelta(hours=2), "2099_03_CHI_DET", "spread", -2.5, 5, bounds=True),
            _row(upcoming - timedelta(hours=2), "2099_03_CHI_DET", "total", 45, 5, bounds=True),
            _row(upcoming + timedelta(minutes=10), "2099_03_CHI_DET", "spread", 11, 9, bounds=True),
            _row(upcoming + timedelta(minutes=10), "2099_03_CHI_DET", "total", 55, 9, bounds=True),
        ],
    )
    games = root / "src" / "content" / "games"
    seeded = {
        "2099_02_CHI_DET": _seed_card(games / "2099_02_CHI_DET.json", "2099_02_CHI_DET"),
        "2099_02_TEN_HOU": _seed_card(games / "2099_02_TEN_HOU.json", "2099_02_TEN_HOU"),
    }
    written = _cards(root, tmp_path, fixtures)
    assert written.returncode == 0, written.stderr + written.stdout

    closed = json.loads((games / "2099_02_CHI_DET.json").read_text(encoding="utf-8"))
    assert closed["line_latest"]["ts"] == format_ts(finished - timedelta(minutes=15))
    assert closed["line_latest"]["home_spread"] == -6.5
    assert closed["line_latest"]["total"] == 41.5
    assert closed["line_latest"]["n_books"] == 9
    assert closed["line_latest"] == closed["line_history"][-1]
    assert format_ts(finished - timedelta(minutes=2)) not in _stamps(closed)
    assert format_ts(finished + timedelta(minutes=10)) not in _stamps(closed)
    assert "close_ts" not in closed
    assert "closing_line" not in closed

    thin = json.loads((games / "2099_02_TEN_HOU.json").read_text(encoding="utf-8"))
    assert thin["line_latest"]["ts"] == format_ts(finished - timedelta(minutes=20))
    assert thin["line_latest"]["home_spread"] == -2.5
    assert thin["line_latest"]["n_books"] == 2
    assert [point["home_spread"] for point in thin["line_history"]] == [-3, -2.5]
    assert format_ts(finished + timedelta(minutes=5)) not in _stamps(thin)
    for game_id, before in seeded.items():
        after = json.loads((games / f"{game_id}.json").read_text(encoding="utf-8"))
        assert _without_lines(after) == _without_lines(before)

    upcoming_card = json.loads((games / "2099_03_CHI_DET.json").read_text(encoding="utf-8"))
    assert upcoming_card["line_latest"]["ts"] == format_ts(upcoming + timedelta(minutes=10))
    assert upcoming_card["line_latest"]["home_spread"] == 11
    for name in ("2099_03_KC_DEN.json", "2099_03_MIN_GB.json", "2099_03_TEN_HOU.json"):
        assert (games / name).read_bytes() == (GOLDEN / name).read_bytes()


def test_finished_week_patch_leaves_every_non_line_field_unchanged(tmp_path: Path):
    root, fixtures, before = _seeded_finished_week(tmp_path)
    original = (root / "src" / "content" / "games" / "2099_02_CHI_DET.json").read_text(encoding="utf-8")
    written = _cards(root, tmp_path, fixtures, week="2099-02")
    assert written.returncode == 0, written.stderr + written.stdout
    path = root / "src" / "content" / "games" / "2099_02_CHI_DET.json"
    updated = path.read_text(encoding="utf-8")
    after = json.loads(updated)
    assert _without_lines(after) == _without_lines(before)
    assert _mask_lines(updated) == _mask_lines(original)
    assert after["line_latest"]["home_spread"] == -6.5
    assert after["line_latest"]["n_books"] == 9
    assert after["generated_at"] == "2099-09-01T00:00:00Z"
    assert after["data_through_week"] == 1
    assert "2099-09-01T00:00:00Z" in updated
    assert "Keep this forecast" in updated


def test_finished_week_patch_keeps_weather_when_the_forecast_would_be_null(tmp_path: Path):
    """A retractable finished card must not ask NWS again. The stored forecast stays."""
    root, fixtures, before = _seeded_finished_week(tmp_path)
    database = tmp_path / "football-weather.duckdb"
    built = run_cli(
        [
            "build-db",
            "--root",
            str(root),
            "--season",
            "2099",
            "--out",
            str(database),
            "--fixtures",
            str(fixtures),
        ]
    )
    assert built.returncode == 0, built.stderr

    def boom(*_args, **_kwargs):
        raise AssertionError("finished-week card asked for a forecast")

    write_cards(root, database, parse_ts(AS_OF), weeks={(2099, 2)}, transport=boom)
    after = json.loads((root / "src" / "content" / "games" / "2099_02_TEN_HOU.json").read_text(encoding="utf-8"))
    assert after["sections"]["weather"] == before["sections"]["weather"]
    assert after["sections"]["weather"]["temp_f"]["value"] == 72
    assert after["sections"]["weather"]["summary"] == "Keep this forecast"
    assert after["generated_at"] == before["generated_at"]
    assert after["data_through_week"] == before["data_through_week"]


def test_finished_game_with_no_card_on_disk_is_skipped(tmp_path: Path):
    root, fixtures = _repo(tmp_path)
    games = root / "src" / "content" / "games"
    written = _cards(root, tmp_path, fixtures, week="2099-02")
    assert written.returncode == 0, written.stderr + written.stdout
    assert "cards skipped 2099_02_CHI_DET (no card on disk)" in written.stdout
    assert "cards skipped 4 finished game(s) with no card" in written.stdout
    assert list(games.glob("*.json")) == []


def test_requested_open_week_with_a_score_ends_on_the_close(tmp_path: Path):
    """--week rebuilds that week even when the schedule still calls it open."""
    root, fixtures = _repo(tmp_path)
    _set_score(fixtures / "schedules.csv", "2099_03_KC_DEN", 17, 20)
    kick = kickoff_utc_from_parts("2099-09-21", "20:20")
    assert kick is not None
    _append_w03(
        fixtures / "lines" / "2099_w03.csv",
        [
            _row(kick - timedelta(minutes=30), "2099_03_KC_DEN", "spread", -3, 9, bounds=True),
            _row(kick - timedelta(minutes=30), "2099_03_KC_DEN", "total", 44, 9, bounds=True),
            _row(kick - timedelta(minutes=2), "2099_03_KC_DEN", "spread", 8, 9, bounds=True),
            _row(kick - timedelta(minutes=2), "2099_03_KC_DEN", "total", 50, 9, bounds=True),
        ],
    )
    default = _cards(root, tmp_path, fixtures)
    assert default.returncode == 0, default.stderr + default.stdout
    games = root / "src" / "content" / "games"
    untouched = json.loads((games / "2099_03_KC_DEN.json").read_text(encoding="utf-8"))
    assert untouched["line_latest"]["home_spread"] == 8
    assert untouched["line_latest"]["ts"] == format_ts(kick - timedelta(minutes=2))

    for path in games.glob("*.json"):
        path.unlink()
    limited = _cards(root, tmp_path, fixtures, week="2099-03")
    assert limited.returncode == 0, limited.stderr + limited.stdout
    forced = json.loads((games / "2099_03_KC_DEN.json").read_text(encoding="utf-8"))
    assert forced["line_latest"]["home_spread"] == -3
    assert forced["line_latest"]["ts"] == format_ts(kick - timedelta(minutes=30))
    assert format_ts(kick - timedelta(minutes=2)) not in _stamps(forced)
    names = sorted(path.name for path in games.glob("*.json"))
    assert names == list(WEEK3)


def test_cards_path_makes_no_odds_calls(tmp_path: Path, monkeypatch):
    source = inspect.getsource(apply_stored_close)
    cards_source = Path(inspect.getfile(apply_stored_close)).read_text(encoding="utf-8")
    main_source = (ROOT / "pipeline" / "football_pipeline" / "__main__.py").read_text(encoding="utf-8")
    weekly = (ROOT / ".github" / "workflows" / "weekly.yml").read_text(encoding="utf-8")
    assert "OddsClient" not in cards_source
    assert "get_odds" not in cards_source
    assert "get_events" not in cards_source
    assert "api.the-odds-api.com" not in cards_source
    assert "ODDS_API_KEY" not in cards_source
    assert "the-odds-api" not in source
    cards_fn = main_source.split("def _cards", 1)[1].split("\ndef ", 1)[0]
    assert "OddsClient" not in cards_fn
    assert "get_odds" not in cards_fn
    assert "ODDS_API_KEY" not in weekly
    assert "football_pipeline dispatch" not in weekly
    assert "football_pipeline cards" in weekly

    def refuse(*_args, **_kwargs):
        raise AssertionError("Odds API client was used")

    monkeypatch.setattr(OddsClient, "__init__", refuse)
    monkeypatch.setattr(OddsClient, "get_odds", refuse)
    monkeypatch.setattr(OddsClient, "get_events", refuse)
    root, fixtures = _repo(tmp_path)
    database = tmp_path / "football-odds.duckdb"
    built = run_cli(
        [
            "build-db",
            "--root",
            str(root),
            "--season",
            "2099",
            "--out",
            str(database),
            "--fixtures",
            str(fixtures),
        ]
    )
    assert built.returncode == 0, built.stderr
    write_cards(root, database, parse_ts(AS_OF), nws_fixtures=fixtures / "nws")
    for name in WEEK3:
        assert (root / "src" / "content" / "games" / name).read_bytes() == (GOLDEN / name).read_bytes()


def test_week_flag_rejects_a_week_that_is_not_scheduled(tmp_path: Path):
    assert parse_card_week("2026-12") == (2026, 12)
    root, fixtures = _repo(tmp_path)
    missing = _cards(root, tmp_path, fixtures, week="2099-99")
    assert missing.returncode != 0
    assert "2099 wk99" in missing.stderr


def _seed_card(path: Path, game_id: str) -> dict:
    """A committed card whose non-line fields the patch must not touch."""
    home = game_id.rsplit("_", 1)[-1]
    away = game_id.split("_")[2]
    card = {
        "schema_version": 1,
        "game_id": game_id,
        "season": 2099,
        "week": 2,
        "kickoff_utc": "2099-09-14T17:00:00Z",
        "home": home,
        "away": away,
        "venue": "Seed Stadium",
        "roof": "outdoors",
        "surface": "grass",
        "home_rest": 7,
        "away_rest": 14,
        "line_open": {"ts": "2099-01-01T00:00:00Z", "home_spread": 1, "total": 1, "n_books": 1},
        "line_latest": {"ts": "2099-01-01T00:00:00Z", "home_spread": 1, "total": 1, "n_books": 1},
        "line_history": [{"ts": "2099-01-01T00:00:00Z", "home_spread": 1, "total": 1, "n_books": 1}],
        "generated_at": "2099-09-01T00:00:00Z",
        "data_through_week": 1,
        "sources": ["nflverse_schedules"],
        "injuries_status": "pending",
        "sections": {
            "weather": {
                "mode": "outdoor",
                "temp_f": {"value": 72, "source": "nws", "sample": None, "range": "keep"},
                "wind_mph": {"value": 5, "source": "nws", "sample": None, "range": "keep"},
                "precip_prob_pct": {"value": 10, "source": "nws", "sample": None, "range": "keep"},
                "summary": "Keep this forecast",
            }
        },
    }
    path.write_text(json.dumps(card, indent=2) + "\n", encoding="utf-8")
    return card


def _without_lines(card: dict) -> dict:
    kept = dict(card)
    for key in ("line_open", "line_latest", "line_history"):
        kept.pop(key, None)
    return kept


def _mask_lines(text: str) -> str:
    from football_pipeline.cards import _mask_line_values

    return _mask_line_values(text)


def _seeded_finished_week(tmp_path: Path) -> tuple[Path, Path, dict]:
    root, fixtures = _repo(tmp_path)
    finished = kickoff_utc_from_parts("2099-09-14", "13:00")
    assert finished is not None
    _write_lines(
        fixtures / "lines" / "2099_w02.csv",
        [
            _row(finished - timedelta(days=2), "2099_02_CHI_DET", "spread", -7, 6),
            _row(finished - timedelta(days=2), "2099_02_CHI_DET", "total", 44, 6),
            _row(finished - timedelta(minutes=15), "2099_02_CHI_DET", "spread", -6.5, 9),
            _row(finished - timedelta(minutes=15), "2099_02_CHI_DET", "total", 41.5, 9),
            _row(finished - timedelta(minutes=2), "2099_02_CHI_DET", "spread", -1, 9),
            _row(finished - timedelta(minutes=2), "2099_02_CHI_DET", "total", 50, 9),
            _row(finished - timedelta(days=1), "2099_02_TEN_HOU", "spread", -3, 9),
            _row(finished - timedelta(days=1), "2099_02_TEN_HOU", "total", 47, 9),
            _row(finished - timedelta(minutes=20), "2099_02_TEN_HOU", "spread", -2.5, 2),
            _row(finished - timedelta(minutes=20), "2099_02_TEN_HOU", "total", 46, 2),
        ],
    )
    games = root / "src" / "content" / "games"
    chi = _seed_card(games / "2099_02_CHI_DET.json", "2099_02_CHI_DET")
    _seed_card(games / "2099_02_TEN_HOU.json", "2099_02_TEN_HOU")
    return root, fixtures, chi


def _point(stamp: datetime, spread: float, books: int, total: float = 41.5) -> dict:
    return {
        "ts": format_ts(stamp),
        "home_spread": spread,
        "total": total,
        "n_books": books,
    }


def _stamps(card: dict) -> list[str]:
    return [point["ts"] for point in card["line_history"]]


def _row(
    stamp: datetime,
    game_id: str,
    market: str,
    line: float,
    books: int,
    *,
    bounds: bool = False,
) -> list[str]:
    cells = [format_ts(stamp), game_id, market, _num(line), str(books)]
    if bounds:
        cells.extend(["", ""])
    return cells


def _num(value: float) -> str:
    text = format(value, "f").rstrip("0").rstrip(".")
    return text or "0"


def _write_lines(path: Path, rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(["snapshot_ts", "game_id", "market", "line", "n_books"])
        writer.writerows(rows)


def _append_w03(path: Path, rows: list[list[str]]) -> None:
    text = path.read_text(encoding="utf-8")
    if text and not text.endswith("\n"):
        text += "\n"
        path.write_text(text, encoding="utf-8")
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerows(rows)


def _set_score(path: Path, game_id: str, away: int, home: int) -> None:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        fieldnames = reader.fieldnames
        rows = list(reader)
    assert fieldnames is not None
    found = False
    for row in rows:
        if row["game_id"] == game_id:
            row["away_score"] = str(away)
            row["home_score"] = str(home)
            found = True
    assert found
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "repo"
    (root / "src" / "content" / "games").mkdir(parents=True)
    fixtures = tmp_path / "fixtures"
    _copy_tree(CARDS, fixtures)
    return root, fixtures


def _cards(root: Path, tmp_path: Path, fixtures: Path, *, week: str | None = None):
    database = tmp_path / f"football-{week or 'default'}.duckdb"
    built = run_cli(
        [
            "build-db",
            "--root",
            str(root),
            "--season",
            "2099",
            "--out",
            str(database),
            "--fixtures",
            str(fixtures),
        ]
    )
    assert built.returncode == 0, built.stderr
    command = [
        "cards",
        "--root",
        str(root),
        "--db",
        str(database),
        "--as-of",
        AS_OF,
        "--nws-fixtures",
        str(fixtures / "nws"),
    ]
    if week is not None:
        command.extend(["--week", week])
    return run_cli(command)
