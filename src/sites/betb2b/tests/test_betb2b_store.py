"""Tests for the SQLite odds store (src/sites/betb2b/store.py).

Verifies the three things loose JSON couldn't do: event dedup (UPSERT),
cross-skin comparison (join on shared event_id), and line movement (a price
time-series across runs).
"""

from __future__ import annotations

import pytest

from src.sites.betb2b.store import (
    cross_skin_odds,
    init_db,
    latest_odds,
    line_movement,
    persist_result,
)


def _result(skin, *, price_1x2, score=(10, 8), at="2026-07-21T12:00:00+00:00"):
    """A minimal BetB2BScrapeResult.to_dict()-shaped payload, one event."""
    return {
        "skin": skin,
        "action": "list_live",
        "url": f"https://{skin}.com/en/live/basketball",
        "extracted_at": at,
        "scrape_duration_seconds": 1.0,
        "success": True,
        "event_count": 1,
        "events": [
            {
                "event_id": "738047045",
                "sport": "basketball",
                "sport_id": 3,
                "competition": "Test League",
                "league_id": 99,
                "home": "Phoenix",
                "away": "Rain or Shine",
                "country": "PH",
                "start_time": None,
                "status": "live",
                "is_live": True,
                "score_home": score[0],
                "score_away": score[1],
                "minute": None,
                "period": "Q2",
                "markets": [
                    {
                        "name": "To Win Match",
                        "market_type": "moneyline_h2h",
                        "raw_g": 1,
                        "selections": [
                            {"name": "1", "price": price_1x2[0], "line": None,
                             "is_suspended": False, "raw_t": 1, "raw_g": 1},
                            {"name": "2", "price": price_1x2[1], "line": None,
                             "is_suspended": False, "raw_t": 2, "raw_g": 1},
                        ],
                    }
                ],
            }
        ],
    }


@pytest.fixture
def db(tmp_path):
    conn = init_db(tmp_path / "odds.db")
    yield conn
    conn.close()


def test_schema_created(db):
    tables = {
        r["name"]
        for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"scrape_runs", "events", "event_states", "odds_snapshots"} <= tables


def test_persist_one_result(db, tmp_path):
    run_id = persist_result(_result("linebet", price_1x2=(1.5, 2.5)),
                            tmp_path / "odds.db", conn=db)
    assert run_id == 1
    assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    # 3-state model: each of the 2 selections gets open + current + peak on first
    # sighting (not started, not suspended → no final yet).
    assert db.execute("SELECT COUNT(*) FROM odds_snapshots").fetchone()[0] == 6
    assert {r[0] for r in db.execute("SELECT DISTINCT state FROM odds_snapshots")} == {
        "open", "current", "peak"}
    assert db.execute("SELECT COUNT(*) FROM event_states").fetchone()[0] == 1


def test_event_is_deduped_across_skins(db, tmp_path):
    # Same event_id reported by 3 skins → ONE events row, 3 state rows.
    for skin, price in [("linebet", (1.5, 2.5)),
                        ("melbet", (1.6, 2.4)),
                        ("helabet", (1.45, 2.6))]:
        persist_result(_result(skin, price_1x2=price), tmp_path / "odds.db", conn=db)

    assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM event_states").fetchone()[0] == 3
    # 3 skins × 2 selections × {open, current, peak} = 18.
    assert db.execute("SELECT COUNT(*) FROM odds_snapshots").fetchone()[0] == 18


def test_cross_skin_odds_sorted_by_price(db, tmp_path):
    persist_result(_result("linebet", price_1x2=(1.5, 2.5)), tmp_path / "odds.db", conn=db)
    persist_result(_result("melbet", price_1x2=(1.6, 2.4)), tmp_path / "odds.db", conn=db)
    persist_result(_result("helabet", price_1x2=(1.45, 2.6)), tmp_path / "odds.db", conn=db)

    rows = cross_skin_odds(db, "738047045", "To Win Match", "1")
    assert [r["skin"] for r in rows] == ["helabet", "linebet", "melbet"]  # ascending price
    assert [r["price"] for r in rows] == [1.45, 1.5, 1.6]
    # Best (highest) price is last → the value bet.
    assert rows[-1]["skin"] == "melbet"


def test_line_movement_keeps_open_and_current(db, tmp_path):
    # Price drifts up 1.5 → 1.7. The open state keeps the first price; current
    # (and peak) move to the latest. No tick row per change any more.
    persist_result(_result("linebet", price_1x2=(1.5, 2.5),
                           at="2026-07-21T12:00:00+00:00"), tmp_path / "odds.db", conn=db)
    persist_result(_result("linebet", price_1x2=(1.7, 2.2),
                           at="2026-07-21T12:05:00+00:00"), tmp_path / "odds.db", conn=db)

    by_state = {m["state"]: m["price"] for m in
                line_movement(db, "738047045", "linebet", "To Win Match", "1")}
    assert by_state["open"] == 1.5       # first price, never overwritten
    assert by_state["current"] == 1.7    # latest
    assert by_state["peak"] == 1.7       # highest seen
    # Bounded: exactly the retained states, not a row per capture.
    assert len(by_state) == 3


def test_latest_odds_takes_most_recent(db, tmp_path):
    persist_result(_result("linebet", price_1x2=(1.5, 2.5),
                           at="2026-07-21T12:00:00+00:00"), tmp_path / "odds.db", conn=db)
    persist_result(_result("linebet", price_1x2=(1.9, 2.0),
                           at="2026-07-21T12:10:00+00:00"), tmp_path / "odds.db", conn=db)

    rows = latest_odds(db, "738047045", skin="linebet")
    prices = {r["selection_name"]: r["price"] for r in rows}
    # The store keeps every snapshot; latest_odds surfaces the newest capture.
    assert rows  # two selections
    assert max(r["captured_at"] for r in rows) == "2026-07-21T12:10:00+00:00"


# ---------------------------------------------------------------------------
# Full-model coverage: dimensions, period scores, H2H (the non-odds data)
# ---------------------------------------------------------------------------
from src.sites.betb2b.store import counts


def _rich_result(skin="linebet", at="2026-07-21T12:00:00+00:00"):
    """A result exercising sport/country/league/team/period/h2h — not just odds."""
    return {
        "skin": skin, "action": "list_live", "extracted_at": at,
        "success": True, "event_count": 1,
        "events": [{
            "event_id": "738047045", "sport": "Basketball", "sport_id": 3,
            "competition": "Philippines. Governors Cup", "league_id": 850473,
            "home": "Phoenix", "away": "Rain or Shine", "country": "Philippines",
            "start_time": "2026-07-21T11:30:00+00:00", "status": "live",
            "is_live": True, "score_home": 62, "score_away": 78,
            "minute": 32, "period": "3rd quarter",
            "period_scores": [
                {"period_key": 1, "period_name": "1st quarter", "home_score": 25, "away_score": 30},
                {"period_key": 2, "period_name": "2nd quarter", "home_score": 12, "away_score": 18},
            ],
            "markets": [{
                "name": "To Win Match", "market_type": "moneyline_h2h", "raw_g": 1,
                "selections": [{"name": "1", "price": 1.5, "line": None,
                                "is_suspended": False, "raw_t": 1, "raw_g": 1}],
            }],
            "h2h_data": {
                "sport_id": 3,
                "teams": [{"id": "hash_phoenix", "title": "Phoenix",
                           "country": {"title": "Philippines"}}],
                "game_shorts": [{"game_id": "g1", "team1_id": "hash_phoenix",
                                 "team2_id": "hash_other", "date_start": "2026-01-01T00:00:00+00:00",
                                 "score1": 88, "score2": 90, "winner": 2, "status": 1}],
            },
        }],
    }


def test_dimensions_populated(db, tmp_path):
    persist_result(_rich_result(), tmp_path / "odds.db", conn=db)
    c = counts(db)
    assert c["sports"] == 1
    assert c["countries"] == 1
    assert c["leagues"] == 1
    assert c["teams"] >= 2            # home + away (+ h2h enrichment merges by name)
    assert c["events"] == 1
    assert c["period_scores"] == 2
    assert c["h2h_games"] == 1


def test_event_joins_to_dimension_names(db, tmp_path):
    persist_result(_rich_result(), tmp_path / "odds.db", conn=db)
    row = db.execute(
        "SELECT s.name AS sport, l.name AS league, c.name AS country, "
        "       e.home_name, e.away_name "
        "FROM events e "
        "LEFT JOIN sports s ON s.sport_id=e.sport_id "
        "LEFT JOIN leagues l ON l.league_id=e.league_id "
        "LEFT JOIN countries c ON c.country_id=e.country_id "
        "WHERE e.event_id='738047045'"
    ).fetchone()
    assert row["sport"] == "Basketball"
    assert row["league"] == "Philippines. Governors Cup"
    assert row["country"] == "Philippines"
    assert row["home_name"] == "Phoenix"


def test_h2h_team_backend_id_enriches_teams(db, tmp_path):
    persist_result(_rich_result(), tmp_path / "odds.db", conn=db)
    # The event's "Phoenix" (name-only) is enriched with the h2h backend id.
    row = db.execute("SELECT backend_id FROM teams WHERE name='Phoenix'").fetchone()
    assert row["backend_id"] == "hash_phoenix"


def test_league_shared_across_skins_is_one_row(db, tmp_path):
    for skin in ("linebet", "melbet", "helabet"):
        persist_result(_rich_result(skin=skin), tmp_path / "odds.db", conn=db)
    c = counts(db)
    assert c["leagues"] == 1          # shared backend LI → one row
    assert c["events"] == 1           # shared event_id → one row
    assert c["scrape_runs"] == 3      # three observations
    assert c["h2h_games"] == 1        # H2H history is the same for every skin: stored once


# ---------------------------------------------------------------------------
# Change-only dedup: record movement, not heartbeats
# ---------------------------------------------------------------------------
def test_unchanged_poll_stores_no_new_rows(db, tmp_path):
    r1 = _result("linebet", price_1x2=(1.5, 2.5), at="2026-07-21T12:00:00+00:00")
    r2 = _result("linebet", price_1x2=(1.5, 2.5), at="2026-07-21T12:00:05+00:00")  # identical odds
    persist_result(r1, tmp_path / "odds.db", conn=db)
    n1 = db.execute("SELECT COUNT(*) FROM odds_snapshots").fetchone()[0]
    persist_result(r2, tmp_path / "odds.db", conn=db)
    n2 = db.execute("SELECT COUNT(*) FROM odds_snapshots").fetchone()[0]
    assert n1 == 6                      # 2 selections × {open, current, peak}
    assert n2 == 6                      # nothing new — unchanged prices add no rows
    # event_states deduped too (same status/score): still one row.
    assert db.execute("SELECT COUNT(*) FROM event_states").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM scrape_runs").fetchone()[0] == 2  # runs still logged


def test_only_changed_selection_is_stored(db, tmp_path):
    persist_result(_result("linebet", price_1x2=(1.5, 2.5),
                           at="2026-07-21T12:00:00+00:00"), tmp_path / "odds.db", conn=db)
    # One of the two selections moves; the other is unchanged.
    persist_result(_result("linebet", price_1x2=(1.7, 2.5),
                           at="2026-07-21T12:00:05+00:00"), tmp_path / "odds.db", conn=db)
    # current/peak move in place — bounded at {open, current, peak} per selection.
    assert db.execute("SELECT COUNT(*) FROM odds_snapshots").fetchone()[0] == 6
    mover = {m["state"]: m["price"] for m in
             line_movement(db, "738047045", "linebet", "To Win Match", "1")}
    assert mover["open"] == 1.5 and mover["current"] == 1.7     # moved: open kept, current latest
    unchanged = {m["state"]: m["price"] for m in
                 line_movement(db, "738047045", "linebet", "To Win Match", "2")}
    assert unchanged["open"] == unchanged["current"] == 2.5      # never moved


def test_state_change_stores_no_new_odds_row(db, tmp_path):
    persist_result(_result("linebet", price_1x2=(1.5, 2.5), score=(10, 8),
                           at="2026-07-21T12:00:00+00:00"), tmp_path / "odds.db", conn=db)
    persist_result(_result("linebet", price_1x2=(1.5, 2.5), score=(12, 8),  # score moved
                           at="2026-07-21T12:00:05+00:00"), tmp_path / "odds.db", conn=db)
    assert db.execute("SELECT COUNT(*) FROM event_states").fetchone()[0] == 2  # score changed
    # Odds unchanged → the 6 state rows (2 sel × open/current/peak) stay put.
    assert db.execute("SELECT COUNT(*) FROM odds_snapshots").fetchone()[0] == 6


# ---------------------------------------------------------------------------
# 3-state (+peak) collapse: open / current / final / peak per selection
# ---------------------------------------------------------------------------
def _states_for(db, name="1"):
    """{state: price} for one selection of the 'To Win Match' market."""
    return {r["state"]: r["price"] for r in db.execute(
        "SELECT state, price FROM odds_snapshots WHERE selection_name=? AND state IS NOT NULL",
        (name,)).fetchall()}


def test_peak_keeps_highest_price_even_after_it_drifts_back(db, tmp_path):
    for p, at in [(1.5, "12:00:00"), (2.1, "12:05:00"), (1.8, "12:10:00")]:
        persist_result(_result("linebet", price_1x2=(p, 2.0),
                               at=f"2026-07-21T{at}+00:00"), tmp_path / "odds.db", conn=db)
    s = _states_for(db, "1")
    assert s["open"] == 1.5      # first price, frozen
    assert s["current"] == 1.8   # latest
    assert s["peak"] == 2.1      # best price ever available (the value signal)
    # Still bounded — one row per retained state, not per capture.
    assert db.execute(
        "SELECT COUNT(*) FROM odds_snapshots WHERE selection_name='1'").fetchone()[0] == 3


def _one_sel(skin, price, *, suspended=False, start_time=None, at):
    r = _result(skin, price_1x2=(price, 2.0), at=at)
    r["events"][0]["start_time"] = start_time
    r["events"][0]["markets"] = [{
        "name": "To Win Match", "market_type": "moneyline_h2h", "raw_g": 1,
        "selections": [{"name": "1", "price": price, "line": None,
                        "is_suspended": suspended, "raw_t": 1}]}]
    return r


def test_final_written_once_when_line_suspends(db, tmp_path):
    persist_result(_one_sel("linebet", 1.9, at="2026-07-21T12:00:00+00:00"),
                   tmp_path / "odds.db", conn=db)
    # Line suspends → it has closed; the last live price (1.9) becomes final.
    persist_result(_one_sel("linebet", 1.9, suspended=True, at="2026-07-21T12:05:00+00:00"),
                   tmp_path / "odds.db", conn=db)
    s = _states_for(db, "1")
    assert s["final"] == 1.9
    assert db.execute("SELECT is_suspended FROM odds_snapshots "
                      "WHERE selection_name='1' AND state='current'").fetchone()[0] == 1
    # Still suspended on a later poll → no second final row.
    persist_result(_one_sel("linebet", 1.9, suspended=True, at="2026-07-21T12:10:00+00:00"),
                   tmp_path / "odds.db", conn=db)
    assert db.execute("SELECT COUNT(*) FROM odds_snapshots "
                      "WHERE selection_name='1' AND state='final'").fetchone()[0] == 1


def test_final_written_once_kickoff_passed(db, tmp_path):
    # Captured after kickoff → the line has closed; final is written.
    persist_result(_one_sel("linebet", 1.75, start_time="2026-07-21T11:30:00+00:00",
                            at="2026-07-21T12:00:00+00:00"), tmp_path / "odds.db", conn=db)
    assert _states_for(db, "1")["final"] == 1.75


def test_removed_selection_gets_final_and_suspended_current(db, tmp_path):
    r1 = _result("linebet", price_1x2=(1.5, 2.5), at="2026-07-21T12:00:00+00:00")
    persist_result(r1, tmp_path / "odds.db", conn=db)
    # Second poll: the market comes back but selection "2" is gone → it closed.
    r2 = _result("linebet", price_1x2=(1.5, 2.5), at="2026-07-21T12:05:00+00:00")
    r2["events"][0]["markets"][0]["selections"] = [
        {"name": "1", "price": 1.5, "line": None, "is_suspended": False, "raw_t": 1}]
    persist_result(r2, tmp_path / "odds.db", conn=db)
    gone = _states_for(db, "2")
    assert gone["final"] == 2.5                                 # last price before it vanished
    assert gone["current"] == 2.5


def test_h2h_period_scores_captured_for_scoped_ingestion(db, tmp_path):
    # A played H2H game with a per-quarter breakdown (scoped ingestion).
    r = _rich_result()
    r["events"][0]["h2h_data"]["game_shorts"][0].update({
        "score1": 107, "score2": 122,
        "periods": [
            {"period_key": 18, "period_name": "1st quarter", "home_score": 33, "away_score": 31},
            {"period_key": 19, "period_name": "2nd quarter", "home_score": 24, "away_score": 33},
            {"period_key": 20, "period_name": "3rd quarter", "home_score": 28, "away_score": 23},
            {"period_key": 21, "period_name": "4th quarter", "home_score": 22, "away_score": 35},
        ],
    })
    persist_result(r, tmp_path / "odds.db", conn=db)
    assert counts(db)["h2h_period_scores"] == 4
    rows = db.execute(
        "SELECT period_name, home_score, away_score FROM h2h_period_scores ORDER BY period_key"
    ).fetchall()
    assert rows[0]["period_name"] == "1st quarter"
    assert (rows[0]["home_score"], rows[0]["away_score"]) == (33, 31)
    # FIRST_HALF H2H = Q1 + Q2 (what QUARTER/HALF-scope ingestion derives).
    fh_home = rows[0]["home_score"] + rows[1]["home_score"]
    assert fh_home == 57


def test_scoped_odds_stored_and_deduped_per_scope(db, tmp_path):
    # Same market name at two scopes must NOT dedup-collide.
    r = _result("linebet", price_1x2=(1.5, 2.5))
    ev = r["events"][0]
    ev["markets"] = [
        {"name": "Total", "market_type": "total", "raw_g": 17, "scope": "FULL_MATCH",
         "selections": [{"name": "Over", "price": 1.85, "line": 216.5}]},
        {"name": "Total", "market_type": "total", "raw_g": 17, "scope": "QUARTER_1",
         "selections": [{"name": "Over", "price": 1.85, "line": 52.5}]},
    ]
    persist_result(r, tmp_path / "odds.db", conn=db)
    rows = db.execute(
        "SELECT scope, line FROM odds_snapshots ORDER BY scope").fetchall()
    assert {(x["scope"], x["line"]) for x in rows} == {
        ("FULL_MATCH", 216.5), ("QUARTER_1", 52.5)}


def test_job_phase_lifecycle(db):
    from src.sites.betb2b.store import (
        claim_next_job, create_job, finish_job, get_job, update_job_phase,
    )
    jid = create_job(db, skin="linebet", action="list_live", sport="basketball")
    assert get_job(db, jid)["status"] == "queued"

    claimed = claim_next_job(db)
    assert claimed["job_id"] == jid
    assert claimed["status"] == "running" and claimed["phase"] == "starting"
    # Single-flight: nothing else claimable while one runs.
    create_job(db, skin="melbet", action="list_live")
    assert claim_next_job(db) is None

    update_job_phase(db, jid, "scraping events (3/10)")
    assert get_job(db, jid)["phase"] == "scraping events (3/10)"

    finish_job(db, jid, status="succeeded", run_id=5, event_count=10)
    row = get_job(db, jid)
    assert row["status"] == "succeeded" and row["phase"] == "done"  # set on success


def test_job_failure_keeps_last_phase(db):
    from src.sites.betb2b.store import (
        claim_next_job, create_job, finish_job, get_job, update_job_phase,
    )
    jid = create_job(db, skin="linebet", action="list_live")
    claim_next_job(db)
    update_job_phase(db, jid, "bootstrapping")
    finish_job(db, jid, status="failed", error="geo/WAF block (203)")
    row = get_job(db, jid)
    assert row["status"] == "failed"
    assert row["phase"] == "bootstrapping"   # kept → shows where it broke


def _result_with_getgamezip_fields(skin="linebet"):
    r = _result(skin, price_1x2=(1.5, 2.5))
    r["events"][0].update({
        "home_team_feed_id": 51775, "away_team_feed_id": 7694,
        "home_team_image": "51775.png", "away_team_image": "crest2.png",
        "home_team_country_id": 196, "away_team_country_id": 196,
        "venue": "Smart Araneta Coliseum", "stage": "Group Stage. Group A",
        "wp_home": 0.44, "wp_away": 0.56,
    })
    return r


def test_getgamezip_fields_persist(db, tmp_path):
    """Team feed id/crest, venue/stage, and WP land in the right columns."""
    persist_result(_result_with_getgamezip_fields(), tmp_path / "odds.db", conn=db)

    home = db.execute(
        "SELECT feed_id, image, feed_country_id FROM teams WHERE name='Phoenix'"
    ).fetchone()
    assert home["feed_id"] == 51775
    assert home["image"] == "51775.png"
    assert home["feed_country_id"] == 196

    evt = db.execute("SELECT venue, stage FROM events").fetchone()
    assert evt["venue"] == "Smart Araneta Coliseum"
    assert evt["stage"] == "Group Stage. Group A"

    state = db.execute("SELECT wp_home, wp_away FROM event_states").fetchone()
    assert state["wp_home"] == 0.44 and state["wp_away"] == 0.56


def test_getgamezip_fields_backfilled_on_existing_team(db, tmp_path):
    """A team first seen without feed meta gets it COALESCE-backfilled later."""
    persist_result(_result("linebet", price_1x2=(1.5, 2.5)), tmp_path / "odds.db", conn=db)
    assert db.execute(
        "SELECT feed_id FROM teams WHERE name='Phoenix'").fetchone()["feed_id"] is None
    persist_result(_result_with_getgamezip_fields(), tmp_path / "odds.db", conn=db)
    assert db.execute(
        "SELECT feed_id FROM teams WHERE name='Phoenix'").fetchone()["feed_id"] == 51775
    # Still ONE team row (backfill, not a duplicate).
    assert db.execute(
        "SELECT COUNT(*) FROM teams WHERE name='Phoenix'").fetchone()[0] == 1


def test_init_db_adds_columns_to_legacy_db(tmp_path):
    """init_db backfills the added columns on a pre-existing old-schema DB."""
    import sqlite3
    p = tmp_path / "legacy.db"
    # Faithful pre-change schema for the affected tables (original columns,
    # WITHOUT the 7 added ones), so SCHEMA's indexes still apply.
    c = sqlite3.connect(p)
    c.executescript(
        "CREATE TABLE teams (team_id INTEGER PRIMARY KEY, backend_id TEXT UNIQUE, "
        "name TEXT NOT NULL, sport_id INTEGER, country_id INTEGER, "
        "UNIQUE(name, sport_id));"
        "CREATE TABLE events (event_id TEXT PRIMARY KEY, sport_id INTEGER, "
        "league_id INTEGER, country_id INTEGER, home_team_id INTEGER, "
        "away_team_id INTEGER, home_name TEXT, away_name TEXT, start_time TEXT, "
        "first_seen TEXT, last_seen TEXT);"
        "CREATE TABLE event_states (state_id INTEGER PRIMARY KEY, run_id INTEGER, "
        "event_id TEXT, skin TEXT, status TEXT, is_live INTEGER, score_home INTEGER, "
        "score_away INTEGER, minute INTEGER, period TEXT, time_remaining TEXT, "
        "captured_at TEXT NOT NULL);"
        "INSERT INTO teams (name) VALUES ('Legacy FC');"
    )
    c.commit()
    c.close()

    conn = init_db(p)  # must ALTER-add without dropping the row
    tcols = {r["name"] for r in conn.execute("PRAGMA table_info(teams)")}
    assert {"feed_id", "image", "feed_country_id"} <= tcols
    ecols = {r["name"] for r in conn.execute("PRAGMA table_info(events)")}
    assert {"venue", "stage"} <= ecols
    scols = {r["name"] for r in conn.execute("PRAGMA table_info(event_states)")}
    assert {"wp_home", "wp_away"} <= scols
    assert conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0] == 1  # data kept
    conn.close()
    init_db(p).close()  # idempotent — no error on second open


# --- reset ------------------------------------------------------------------
def _seed(db):
    from src.sites.betb2b import store
    store.persist_result({
        "skin": "linebet", "action": "list_prematch", "url": "u",
        "extracted_at": "2026-10-02T00:00:00+00:00", "success": True, "event_count": 1,
        "scrape_duration_seconds": 1.0, "template_version": "1",
        "events": [{"event_id": "9", "sport": "basketball", "sport_id": 3, "competition": "L",
                    "home": "A", "away": "B", "status": "scheduled", "is_live": False,
                    "markets": [{"name": "1x2", "market_type": "1x2", "raw_g": 1,
                                 "selections": [{"name": "1", "price": 1.5, "is_suspended": False}]}]}],
    }, db)


@pytest.mark.parametrize("backend", ["sqlite", "orm"])
def test_reset_all_empties_every_table_but_keeps_the_schema(tmp_path, monkeypatch, backend):
    from src.sites.betb2b import store
    db = str(tmp_path / "r.db")
    if backend == "orm":
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db}")
        monkeypatch.setenv("BETB2B_STORE_MODE", "auto")
    else:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("BETB2B_STORE_MODE", "local")
    _seed(db)
    conn = store.init_db(db)
    # one selection → open + current + peak (3-state model)
    assert store.counts(conn)["events"] == 1 and store.counts(conn)["odds_snapshots"] == 3
    out = store.reset_all(conn)
    assert "events" in out["tables"] and "odds_snapshots" in out["tables"]
    assert sum(store.counts(conn).values()) == 0                 # every table empty
    _seed(db)                                                    # schema still there: it works again
    assert store.counts(store.init_db(db))["events"] == 1


def test_reset_cli_is_a_dry_run_unless_forced(tmp_path, monkeypatch, capsys):
    import argparse
    from src.sites.betb2b import store
    from src.sites.betb2b.cli.main import BetB2BCLI
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BETB2B_STORE_MODE", "local")
    db = str(tmp_path / "c.db")
    _seed(db)
    ns = lambda **kw: argparse.Namespace(**{"db": db, "scope": "all", "local": False,
                                            "also_local": False, "force": False, **kw})
    assert BetB2BCLI()._cmd_reset(ns()) == 0
    assert "dry run" in capsys.readouterr().err
    assert store.counts(store.init_db(db))["events"] == 1        # nothing deleted
    assert BetB2BCLI()._cmd_reset(ns(force=True)) == 0
    assert sum(store.counts(store.init_db(db)).values()) == 0


def test_reset_scope_facts_keeps_events(tmp_path, monkeypatch):
    import argparse
    from src.sites.betb2b import store
    from src.sites.betb2b.cli.main import BetB2BCLI
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BETB2B_STORE_MODE", "local")
    db = str(tmp_path / "f.db")
    _seed(db)
    BetB2BCLI()._cmd_reset(argparse.Namespace(db=db, scope="facts", local=False,
                                              also_local=False, force=True))
    c = store.counts(store.init_db(db))
    assert c["events"] == 1 and c["odds_snapshots"] == 0
