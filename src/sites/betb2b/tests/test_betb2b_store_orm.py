"""ORM store path exercised on SQLite via DATABASE_URL.

Setting ``DATABASE_URL`` routes ``store`` through :mod:`store_orm` (the same
code that writes Supabase Postgres in prod), so this verifies the ORM logic —
dialect upserts, change-only dedup, jobs, queries — without a Postgres server.
The Postgres dialect uses the identical statements and is verified live.
"""

from __future__ import annotations

import pytest

from src.sites.betb2b import store


@pytest.fixture
def orm_conn(tmp_path, monkeypatch):
    # Force the ORM path, but on SQLite so no server is needed. A fresh engine
    # per URL means the tmp file is isolated per test.
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path/'orm.db'}")
    import src.sites.betb2b.store_orm as som
    som._engines.clear()          # don't reuse an engine from another test's URL
    conn = store.init_db()
    yield conn
    conn.close()


def _rich_result(skin="linebet", at="2026-07-27T12:00:00+00:00"):
    return {
        "skin": skin, "action": "list_live", "url": "u", "extracted_at": at,
        "success": True, "event_count": 1, "scrape_duration_seconds": 1.0,
        "template_version": "1.0.0",
        "events": [{
            "event_id": "739052498", "sport": "basketball", "sport_id": 3,
            "competition": "PBA", "league_id": 850473, "home": "Nlex", "away": "San Miguel",
            "country": "Philippines", "start_time": "2026-07-27T13:00:00+00:00",
            "status": "live", "is_live": True, "score_home": 10, "score_away": 8,
            "period": "Q2", "home_team_feed_id": 51775, "away_team_feed_id": 7694,
            "home_team_image": "a.png", "away_team_image": "b.png",
            "home_team_country_id": 196, "away_team_country_id": 196,
            "venue": "Araneta", "stage": "Group A", "wp_home": 0.44, "wp_away": 0.56,
            "period_scores": [{"period_key": 18, "period_name": "Q1", "home_score": 22, "away_score": 20}],
            "markets": [{"name": "Total", "market_type": "total", "raw_g": 17, "scope": "FULL_MATCH",
                "selections": [
                    {"name": "Over", "price": 1.85, "line": 216.5, "is_suspended": False, "raw_t": 9},
                    {"name": "Under", "price": 1.95, "line": 216.5, "is_suspended": False, "raw_t": 10}]}],
            "h2h_data": {"sport_id": 3, "teams": [{"id": "abc", "title": "Nlex", "country": {"title": "Philippines"}}],
                "game_shorts": [{"game_id": "g1", "team1_id": "abc", "team2_id": "def",
                    "date_start": 1752183000, "score1": 81, "score2": 90,
                    "periods": [{"period_key": 18, "period_name": "Q1", "home_score": 15, "away_score": 22}]}]},
            "statistics": [{"rebounds": "40", "assists": "12"}],
            "sub_games": [
                {"sub_game_id": "739738505", "name": "Fouls", "period": None,
                 "period_index": None, "market_count": 17, "sport_id": 3},
                {"sub_game_id": "738518815", "name": None, "period": "1st quarter",
                 "period_index": 1, "market_count": 150, "sport_id": 3}],
        }],
    }


def test_init_db_returns_sqlalchemy_conn_when_database_url_set(orm_conn):
    assert type(orm_conn).__name__ == "Connection"  # SQLAlchemy, not sqlite3


def test_orm_persist_populates_all_tables(orm_conn):
    run_id = store.persist_result(_rich_result(), conn=orm_conn)
    assert run_id == 1
    c = store.counts(orm_conn)
    assert c == {
        "sports": 1, "countries": 1, "leagues": 1, "teams": 2, "events": 1,
        "markets": 1, "sub_games": 2, "scrape_runs": 1, "event_states": 1,
        # 2 selections × {open, current, peak} (start_time in future, not suspended)
        "period_scores": 1, "odds_snapshots": 6, "h2h_games": 1,
        "h2h_period_scores": 1, "statistics": 2, "coverage": 0, "match_stats": 0, "player_stats": 0,
    }


def test_orm_h2h_batch_links_periods_to_right_game(orm_conn):
    """Batched H2H insert must zip returned ids back to the correct game's
    periods. Two events, two distinct games with distinct period scores — each
    h2h_period_scores row must join to the game it belongs to."""
    def _ev(eid, gid, score1, ph):
        return {
            "event_id": eid, "sport": "basketball", "sport_id": 3,
            "competition": "PBA", "league_id": 850473, "home": f"H{eid}", "away": f"A{eid}",
            "h2h_data": {"sport_id": 3, "teams": [],
                "game_shorts": [{"game_id": gid, "team1_id": "t1", "team2_id": "t2",
                    "score1": score1, "score2": 0,
                    "periods": [{"period_key": 1, "period_name": "Q1",
                                 "home_score": ph, "away_score": 0}]}]},
        }
    result = {
        "skin": "linebet", "action": "list_live", "url": "u",
        "extracted_at": "2026-07-27T12:00:00+00:00", "success": True,
        "event_count": 2, "scrape_duration_seconds": 1.0, "template_version": "1.0.0",
        "events": [_ev("E1", "g1", 81, 15), _ev("E2", "g2", 90, 27)],
    }
    store.persist_result(result, conn=orm_conn)
    from sqlalchemy import text
    rows = orm_conn.execute(text(
        "SELECT g.score1, p.home_score FROM h2h_period_scores p "
        "JOIN h2h_games g ON g.id = p.h2h_game_id ORDER BY g.score1")).all()
    # game score1=81 → period home_score 15; score1=90 → 27 (not swapped)
    assert [(r[0], r[1]) for r in rows] == [(81, 15), (90, 27)]


def test_orm_sub_games_persisted_and_upserted(orm_conn):
    store.persist_result(_rich_result(at="2026-07-27T12:00:00+00:00"), conn=orm_conn)
    store.persist_result(_rich_result(at="2026-07-27T13:00:00+00:00"), conn=orm_conn)  # re-run
    from sqlalchemy import text
    rows = orm_conn.execute(text(
        "SELECT sub_game_id, name, period, market_count FROM sub_games ORDER BY sub_game_id")).all()
    # upsert (not duplicate) — 2 distinct sub-games across two runs
    assert [(r[0], r[1], r[2], r[3]) for r in rows] == [
        ("738518815", None, "1st quarter", 150),
        ("739738505", "Fouls", None, 17),
    ]


def test_orm_results_needing_and_record(orm_conn):
    """Results pass: a past real match is 'needing results'; a live
    (status 2) probe captures stat_game_id but stays pending; status 3 stamps the
    final result and clears it from the list."""
    store.persist_result(_rich_result(), conn=orm_conn)   # event 739052498, away set, start 2026-07-27
    assert ("739052498", None) in store.events_needing_results(orm_conn, min_age_seconds=60)

    # live probe: capture the statisticfeed id, still not finished → still pending
    store.record_result(orm_conn, "739052498", stat_game_id="stat9", status=2,
                        score_home=42, score_away=49, at="2026-07-28T00:00:00+00:00")
    assert ("739052498", "stat9") in store.events_needing_results(orm_conn, min_age_seconds=60)

    # finished → final score/winner stamped, removed from the work list
    store.record_result(orm_conn, "739052498", stat_game_id="stat9", status=3,
                        score_home=95, score_away=101, winner=2, at="2026-07-28T01:00:00+00:00")
    assert store.events_needing_results(orm_conn, min_age_seconds=60) == []
    from sqlalchemy import text
    row = orm_conn.execute(text(
        "SELECT final_score_home, final_score_away, winner, result_status, stat_game_id "
        "FROM events WHERE event_id='739052498'")).first()
    assert tuple(row) == (95, 101, 2, 3, "stat9")


def test_orm_results_skips_outrights_and_fresh(orm_conn):
    """needing_results excludes outrights (no away team) and matches younger than min_age."""
    store.persist_result(_rich_result(), conn=orm_conn)   # start 2026-07-27 → old enough
    # nothing qualifies when the age bar is a decade
    assert store.events_needing_results(orm_conn, min_age_seconds=10**9) == []


def test_orm_change_only_dedup(orm_conn):
    store.persist_result(_rich_result(at="2026-07-27T12:00:00+00:00"), conn=orm_conn)
    store.persist_result(_rich_result(at="2026-07-27T12:00:05+00:00"), conn=orm_conn)
    # Identical odds → no new rows; bounded at 2 selections × {open, current, peak}.
    assert store.counts(orm_conn)["odds_snapshots"] == 6
    assert store.counts(orm_conn)["scrape_runs"] == 2


def _one_sel_orm(price, *, suspended=False, at):
    return {
        "skin": "linebet", "action": "list_live", "url": "u", "extracted_at": at,
        "success": True, "event_count": 1, "scrape_duration_seconds": 1.0,
        "template_version": "1.0.0",
        "events": [{
            "event_id": "739052498", "sport": "basketball", "sport_id": 3,
            "competition": "PBA", "league_id": 850473, "home": "Nlex", "away": "San Miguel",
            "country": "Philippines", "start_time": None, "status": "live", "is_live": True,
            "markets": [{"name": "To Win Match", "market_type": "moneyline_h2h", "raw_g": 1,
                "selections": [{"name": "1", "price": price, "line": None,
                                "is_suspended": suspended, "raw_t": 1}]}]}],
    }


def test_orm_peak_and_final_via_dialect_upsert(orm_conn):
    # Exercises on_conflict_do_update (current/peak) + do_nothing (open/final) on
    # the SQLite dialect — the same statements the Postgres dialect runs in prod.
    for p, at in [(1.5, "12:00:00"), (2.1, "12:05:00")]:
        store.persist_result(_one_sel_orm(p, at=f"2026-07-27T{at}+00:00"), conn=orm_conn)
    store.persist_result(_one_sel_orm(2.1, suspended=True, at="2026-07-27T12:10:00+00:00"),
                         conn=orm_conn)
    from sqlalchemy import text
    rows = dict(orm_conn.execute(text(
        "SELECT state, price FROM odds_snapshots WHERE selection_name='1' "
        "AND state IS NOT NULL")).all())
    assert rows["open"] == 1.5      # frozen first price
    assert rows["peak"] == 2.1      # highest ever
    assert rows["current"] == 2.1   # latest
    assert rows["final"] == 2.1     # last live price at suspension
    # Bounded: exactly the four retained states, never a row per run.
    assert orm_conn.execute(text(
        "SELECT COUNT(*) FROM odds_snapshots WHERE selection_name='1'")).scalar() == 4


def test_orm_latest_odds(orm_conn):
    store.persist_result(_rich_result(), conn=orm_conn)
    rows = store.latest_odds(orm_conn, "739052498")
    assert {r["selection_name"] for r in rows} == {"Over", "Under"}
    over = next(r for r in rows if r["selection_name"] == "Over")
    assert over["price"] == 1.85 and over["line"] == 216.5


def test_orm_team_feed_fields_persisted(orm_conn):
    store.persist_result(_rich_result(), conn=orm_conn)
    from sqlalchemy import text
    row = orm_conn.execute(text(
        "SELECT feed_id, image, feed_country_id FROM teams WHERE name='Nlex'")).first()
    assert row[0] == 51775 and row[1] == "a.png" and row[2] == 196


def test_orm_job_lifecycle(orm_conn):
    jid = store.create_job(orm_conn, skin="linebet", action="list_live", sport="basketball")
    assert store.get_job(orm_conn, jid)["status"] == "queued"
    claimed = store.claim_next_job(orm_conn)
    assert claimed["status"] == "running" and claimed["phase"] == "starting"
    # single-flight
    store.create_job(orm_conn, skin="melbet", action="list_live")
    assert store.claim_next_job(orm_conn) is None
    store.update_job_phase(orm_conn, jid, "scraping events (3/10)")
    assert store.get_job(orm_conn, jid)["phase"] == "scraping events (3/10)"
    store.finish_job(orm_conn, jid, status="succeeded", run_id=1, event_count=1)
    done = store.get_job(orm_conn, jid)
    assert done["status"] == "succeeded" and done["phase"] == "done"


def test_orm_job_failure_keeps_phase(orm_conn):
    jid = store.create_job(orm_conn, skin="linebet", action="list_live")
    store.claim_next_job(orm_conn)
    store.update_job_phase(orm_conn, jid, "bootstrapping")
    store.finish_job(orm_conn, jid, status="failed", error="geo/WAF 203")
    row = store.get_job(orm_conn, jid)
    assert row["status"] == "failed" and row["phase"] == "bootstrapping"


def test_backfill_market_names(orm_conn, monkeypatch):
    """The G=<n> name backfill: rename by raw_g, merge into an existing
    correctly-named row (repointing odds), and leave unknown groups honest."""
    from datetime import datetime, timezone
    from sqlalchemy import insert, select
    from src.core.db import get_engine
    from src.sites.betb2b.models import Event, Market, OddsSnapshot, ScrapeRun
    from src.sites.betb2b.scripts import backfill_market_names as bf

    m, o = Market.__table__, OddsSnapshot.__table__
    now = datetime(2026, 8, 5, tzinfo=timezone.utc)
    with get_engine().begin() as c:
        g27 = c.execute(insert(m).values(name="G=27", market_type="european_handicap",
                                         raw_g=27).returning(m.c.market_id)).scalar()
        unknown = c.execute(insert(m).values(name="G=999999", raw_g=999999)
                            .returning(m.c.market_id)).scalar()
        g91 = c.execute(insert(m).values(name="G=91", raw_g=91)
                        .returning(m.c.market_id)).scalar()
        # a newer scrape already created the correctly-named row for G=27
        euro = c.execute(insert(m).values(name="European Handicap",
                                          market_type="european_handicap", raw_g=27)
                         .returning(m.c.market_id)).scalar()
        rid = c.execute(insert(ScrapeRun.__table__).values(skin="linebet", extracted_at=now)
                        .returning(ScrapeRun.__table__.c.run_id)).scalar()
        c.execute(insert(Event.__table__).values(event_id="E1"))
        c.execute(insert(o).values(run_id=rid, event_id="E1", skin="linebet",
                                   market_id=g27, selection_name="W1", price=1.9,
                                   captured_at=now))

    # Dry-run changes nothing.
    counts = bf.run(apply=False, verbose=False)
    assert counts == {"renamed": 1, "merged": 1, "skipped": 1}
    with get_engine().connect() as c:
        assert c.execute(select(m.c.name).where(m.c.market_id == g91)).scalar() == "G=91"

    # Apply: G=91 renamed, G=27 merged into the euro row (odds repointed + deleted),
    # unknown left honest.
    counts = bf.run(apply=True, verbose=False)
    assert counts == {"renamed": 1, "merged": 1, "skipped": 1}
    with get_engine().connect() as c:
        names = dict(c.execute(select(m.c.market_id, m.c.name)).fetchall())
        assert g27 not in names                         # merged away
        assert names[g91] == "Individual Total 1 Even"  # renamed via GS/G table
        assert names[euro] == "European Handicap"
        assert names[unknown] == "G=999999"             # honest, never guessed
        odds_mids = [r[0] for r in c.execute(select(o.c.market_id))]
        assert odds_mids == [euro]                      # repointed to the kept row

    # Idempotent: re-running finds only the unknown.
    assert bf.run(apply=True, verbose=False) == {"renamed": 0, "merged": 0, "skipped": 1}
