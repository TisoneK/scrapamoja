"""Subject/period labels, the coverage record, all-sub-game capture, H2H backfill.

Store behaviour is checked on both backends: the raw-SQLite store and the ORM
store (exercised on SQLite through DATABASE_URL, as in test_betb2b_store_orm).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.sites.betb2b import store
from src.sites.betb2b.extraction.models import Event, Market, MarketType, Selection, Sport
from src.sites.betb2b.labels import (
    build_totals_coverage, classify, period_structure, scope_from_period_name, stat_scope,
)


# --------------------------------------------------------------------------- #
# Vocabulary
# --------------------------------------------------------------------------- #
def test_classify_labels_totals_by_subject_and_period():
    assert classify("Total", "FULL_MATCH") == ("MATCH", "FULL_TIME")
    assert classify("Individual Total Home", "QUARTER_2") == ("HOME_TEAM", "QUARTER_2")
    assert classify("Individual Total Away", "FIRST_HALF") == ("AWAY_TEAM", "HALF_1")
    assert classify("Total", "SECOND_HALF") == ("MATCH", "HALF_2")


def test_non_totals_have_no_subject_and_stat_totals_are_never_points():
    assert classify("Asian Handicap", "FULL_MATCH") == (None, "FULL_TIME")
    # A rebounds sub-game's "Total" counts rebounds — it must not read as match points.
    assert classify("Total", "STAT_REBOUNDS") == (None, "FULL_TIME")


def test_sub_game_names_map_to_scopes():
    assert scope_from_period_name("1 Half") == "FIRST_HALF"
    assert scope_from_period_name("2nd quarter") == "QUARTER_2"
    assert scope_from_period_name("Rebounds") is None
    assert stat_scope("Free Throws Scored") == "STAT_FREE_THROWS_SCORED"
    assert stat_scope("") is None
    # the same stat per period must not collide
    assert stat_scope("Three-Point Field Goals Scored", 2) == "STAT_THREE_POINT_FIELD_GOALS_SCORED__QUARTER_2"
    assert stat_scope("Rebounds", 12) == "STAT_REBOUNDS__SECOND_HALF"
    assert stat_scope("Rebounds", None) == "STAT_REBOUNDS"
    assert classify("Total", "STAT_REBOUNDS__QUARTER_2") == (None, "QUARTER_2")


def test_period_structure_is_per_sport():
    assert len(period_structure(Sport.BASKETBALL)) == 7
    assert period_structure(Sport.FOOTBALL) == ("FULL_TIME", "HALF_1", "HALF_2")
    assert period_structure(Sport.TENNIS) == ("FULL_TIME",)


# --------------------------------------------------------------------------- #
# Coverage statuses
# --------------------------------------------------------------------------- #
def _total(name, scope):
    return {"name": name, "scope": scope, "selections": [
        {"name": "Over", "line": 100.5, "price": 1.9}, {"name": "Under", "line": 100.5, "price": 1.9}]}


def _by(rows):
    return {(r["subject"], r["period"]): r["status"] for r in rows if r["dataset"] == "totals"}


def test_coverage_separates_absent_from_not_looked_at_from_failed():
    markets = [_total("Total", "FULL_MATCH"), _total("Total", "QUARTER_1"),
               _total("Individual Total Home", "QUARTER_1")]
    rows = build_totals_coverage(
        Sport.BASKETBALL, markets, subgames_enabled=True,
        listed_scopes={"QUARTER_1", "QUARTER_2"}, fetch_status={"QUARTER_1": "fetched", "QUARTER_2": "failed"})
    st = _by(rows)
    assert len(st) == 21
    assert st[("MATCH", "FULL_TIME")] == "offered"
    assert st[("HOME_TEAM", "FULL_TIME")] == "not_offered"        # main game fetched, no such market
    assert st[("HOME_TEAM", "QUARTER_1")] == "offered"
    assert st[("AWAY_TEAM", "QUARTER_1")] == "not_offered"        # sub-game fetched, no away line
    assert st[("MATCH", "QUARTER_2")] == "fetch_failed"           # listed, fetch failed
    assert st[("MATCH", "QUARTER_3")] == "not_offered"            # source does not list it


def test_coverage_says_not_attempted_when_we_did_not_ask():
    off = build_totals_coverage(Sport.BASKETBALL, [_total("Total", "FULL_MATCH")],
                                subgames_enabled=False, listed_scopes={"QUARTER_1"}, fetch_status={})
    assert _by(off)[("MATCH", "QUARTER_1")] == "not_attempted"
    stub = build_totals_coverage(Sport.BASKETBALL, [], subgames_enabled=True,
                                 listed_scopes=set(), fetch_status={})
    assert set(_by(stub).values()) == {"not_attempted"}           # no market data at all


# --------------------------------------------------------------------------- #
# Scraper: every labelled sub-game is fetched, failures are recorded
# --------------------------------------------------------------------------- #
class _Feed:
    def __init__(self, fail=()):
        self.fail, self.calls = set(fail), []

    async def fetch_game(self, event_id, *, root="line"):
        self.calls.append(event_id)
        if event_id in self.fail:
            raise RuntimeError("boom")
        return SimpleNamespace(event_id=event_id)


class _Rules:
    def extract_markets_scoped(self, cap, scope):
        m = Market(name="Total", market_type=MarketType.TOTALS,
                   selections=[Selection(name="Over", price=1.9, line=10.5)])
        m.scope = scope
        return [m]


def _scraper(feed, subgames=True):
    from src.sites.betb2b import BetB2BScraper, BetB2BSkinConfig
    from pathlib import Path
    skin = BetB2BSkinConfig.from_yaml(
        str(Path(__file__).resolve().parents[1] / "skins" / "linebet.yaml"))
    skin = skin.with_overrides(features={**skin.features, "subgames": subgames})
    s = BetB2BScraper(skin, proxy_manager=None, telemetry_enabled=False)
    s.feed_client, s.extraction_rules = feed, _Rules()
    return s


def _event():
    return Event(event_id="1", sport=Sport.BASKETBALL, competition="c", home="h", away="a")


_CAP = SimpleNamespace(decoded={"Value": {"SG": [
    {"I": 11, "PN": "1st quarter"}, {"I": 12, "PN": "1 Half"}, {"I": 13, "TG": "Rebounds"},
    {"I": 14, "PN": "2nd quarter"}, {"I": 15},   # 15 = unlabelled special group
    {"I": 16, "TG": "Rebounds", "P": 1}, {"I": 17, "TG": "Rebounds", "P": 2}]}})


@pytest.mark.asyncio
async def test_all_labelled_sub_games_are_fetched_with_their_scope():
    feed, ev = _Feed(fail={"14"}), _event()
    await _scraper(feed)._enrich_with_subgames(ev, _CAP, root="line")
    assert feed.calls == ["11", "12", "13", "14", "16", "17"]   # the unlabelled one is skipped
    assert {m.scope for m in ev.markets} == {"QUARTER_1", "FIRST_HALF", "STAT_REBOUNDS",
                                             "STAT_REBOUNDS__QUARTER_1", "STAT_REBOUNDS__QUARTER_2"}
    assert ev.subgame_fetch == {"QUARTER_1": "fetched", "FIRST_HALF": "fetched",
                                "STAT_REBOUNDS": "fetched", "QUARTER_2": "failed",
                                "STAT_REBOUNDS__QUARTER_1": "fetched", "STAT_REBOUNDS__QUARTER_2": "fetched"}


@pytest.mark.asyncio
async def test_sub_games_can_be_switched_off():
    feed, ev = _Feed(), _event()
    await _scraper(feed, subgames=False)._enrich_with_subgames(ev, _CAP, root="line")
    assert feed.calls == [] and ev.subgame_fetch == {}


def test_finalize_coverage_records_h2h_and_totals():
    s = _scraper(_Feed())
    ok, none, failed, never = _event(), _event(), _event(), _event()
    none.h2h_status, failed.h2h_status = "none", "failed"
    s._finalize_coverage([ok, none, failed, never])
    h2h = [next(r for r in e.coverage if r["dataset"] == "h2h")["status"] for e in (ok, none, failed, never)]
    assert h2h == ["not_attempted", "not_offered", "fetch_failed", "not_attempted"]
    assert all(len(e.coverage) == 23 for e in (ok, none, failed, never))   # 21 totals + h2h + stat_id


# --------------------------------------------------------------------------- #
# Stores (both backends)
# --------------------------------------------------------------------------- #
@pytest.fixture(params=["sqlite", "orm"])
def conn(request, tmp_path, monkeypatch):
    if request.param == "orm":
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path/'orm.db'}")
        import src.sites.betb2b.store_orm as som
        som._engines.clear()
        c = store.init_db()
    else:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        c = store.init_db(tmp_path / "odds.db")
    yield c
    c.close()


def _result(at, status="offered", start=None, h2h=None):
    start = start or (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    return {
        "skin": "linebet", "action": "list_prematch", "url": "u", "extracted_at": at,
        "success": True, "event_count": 1, "events": [{
            "event_id": "E1", "sport": "basketball", "sport_id": 3, "competition": "L",
            "league_id": 1, "home": "Alpha", "away": "Beta", "start_time": start,
            "markets": [
                {"name": "Individual Total Home", "market_type": "total", "raw_g": 15, "scope": "QUARTER_3",
                 "selections": [{"name": "Over", "price": 1.9, "line": 20.5},
                                {"name": "Under", "price": 1.9, "line": 20.5}]},
                {"name": "Total", "market_type": "total", "raw_g": 3, "scope": "STAT_REBOUNDS",
                 "selections": [{"name": "Over", "price": 1.9, "line": 80.5}]}],
            "h2h_data": h2h,
            "coverage": [{"dataset": "totals", "subject": "HOME_TEAM", "period": "QUARTER_3", "status": status},
                         {"dataset": "h2h", "subject": None, "period": None, "status": "fetch_failed"}],
        }],
    }


def _q(conn, sql):
    if store._is_orm(conn):
        from sqlalchemy import text
        return [tuple(r) for r in conn.execute(text(sql)).fetchall()]
    return [tuple(r) for r in conn.execute(sql).fetchall()]


def test_odds_are_stored_with_subject_and_period(conn):
    store.persist_result(_result("2026-10-03T10:00:00+00:00"), conn=conn)
    rows = _q(conn, "SELECT scope, subject, period FROM odds_snapshots ORDER BY scope, selection_name")
    assert ("QUARTER_3", "HOME_TEAM", "QUARTER_3") in rows
    assert ("STAT_REBOUNDS", None, "FULL_TIME") in rows


def test_coverage_is_stored_on_change_only(conn):
    store.persist_result(_result("2026-10-03T10:00:00+00:00"), conn=conn)
    store.persist_result(_result("2026-10-03T10:05:00+00:00"), conn=conn)          # same
    assert _q(conn, "SELECT COUNT(*) FROM coverage")[0][0] == 2
    store.persist_result(_result("2026-10-03T10:10:00+00:00", status="fetch_failed"), conn=conn)
    assert _q(conn, "SELECT COUNT(*) FROM coverage")[0][0] == 3                    # one changed row


def test_h2h_backfill_queue_and_record(conn):
    store.persist_result(_result("2026-10-03T10:00:00+00:00"), conn=conn)
    assert store.events_missing_h2h(conn) == ["E1"]
    run = store.begin_backfill_run(conn, "linebet", "backfill_h2h")
    h2h = {"sport_id": 3, "teams": [{"id": "ta", "title": "Alpha"}, {"id": "tb", "title": "Beta"}],
           "game_shorts": [{"game_id": "g", "team1_id": "ta", "team2_id": "tb", "score1": 90,
                            "score2": 80, "status": 3, "date_start": "2026-01-01T00:00:00+00:00",
                            "periods": [{"period_key": 18, "period_name": "1st quarter",
                                         "home_score": 20, "away_score": 18}]}]}
    store.record_h2h(conn, run, "E1", "linebet", h2h, "offered")
    assert _q(conn, "SELECT COUNT(*) FROM h2h_games")[0][0] == 1
    assert _q(conn, "SELECT home_score FROM h2h_period_scores")[0][0] == 20
    assert store.events_missing_h2h(conn) == []                                    # now stored


def test_source_said_none_is_not_asked_again_until_the_retry_window(conn):
    store.persist_result(_result("2026-10-03T10:00:00+00:00"), conn=conn)
    run = store.begin_backfill_run(conn, "linebet", "backfill_h2h")
    store.record_h2h(conn, run, "E1", "linebet", None, "not_offered",
                     at=datetime.now(timezone.utc).isoformat())
    assert store.events_missing_h2h(conn) == []
    old = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
    store.record_h2h(conn, run, "E1", "linebet", None, "not_offered", at=old)       # latest row is old
    assert store.events_missing_h2h(conn) == ["E1"]


def test_started_matches_are_not_backfilled(conn):
    past = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    store.persist_result(_result("2026-10-03T10:00:00+00:00", start=past), conn=conn)
    assert store.events_missing_h2h(conn) == []


# --------------------------------------------------------------------------- #
# A hard timeout keeps the events already fetched
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_timeout_keeps_the_events_fetched_so_far():
    import asyncio
    s = _scraper(_Feed())
    done, sub = _event(), _event()
    done.event_id, sub.event_id = "10", "11"     # 11 is a sub-game listing, not a match

    async def run_action(**_):
        s._partial_requested = ["10", "11", "12"]
        s._partial_events.extend([done, sub])
        s._partial_sub_ids.add("11")
        await asyncio.sleep(5)                    # the cap fires here
    s._run_action = run_action
    s._started = True
    for hook in ("_enrich_with_h2h", "_enrich_with_stats", "_enrich_with_stat_ids"):
        setattr(s, hook, lambda *a, **k: asyncio.sleep(0))
    res = await s.scrape(action="list_prematch", timeout_seconds=0.05)
    assert [e["event_id"] for e in res["events"]] == ["10"]
    assert res["success"] is True
    assert s.last_fetch_stats["timed_out"] is True
    assert s.last_fetch_stats["failed_ids"] == ["12"]      # 11 is a sub-game listing: not a miss


@pytest.mark.asyncio
async def test_timeout_with_nothing_fetched_is_still_an_error():
    import asyncio
    s = _scraper(_Feed())

    async def run_action(**_):
        await asyncio.sleep(5)
    s._run_action = run_action
    s._started = True
    res = await s.scrape(action="list_prematch", timeout_seconds=0.05)
    assert res["events"] == [] and "timed out" in res["error"]


# --------------------------------------------------------------------------- #
# H2H period labels and honest scores
# --------------------------------------------------------------------------- #
def test_h2h_period_labels_use_the_fixed_vocabulary():
    from src.sites.betb2b.labels import h2h_period_label
    assert h2h_period_label(18, 3) == "QUARTER_1"
    assert h2h_period_label(4, 3) == "OVERTIME_1"          # basketball: overtime, not "4th period"
    assert h2h_period_label(4, 2, "4th period") == "4th period"   # other sports: not claimed
    assert h2h_period_label(2, 1) == "HALF_2"
    assert h2h_period_label(99, 3) == "period_99"          # unknown: stored under its own key


def test_h2h_missing_period_score_is_not_filled_with_zero():
    from src.sites.betb2b import BetB2BSkinConfig
    from src.sites.betb2b.extraction.rules import BetB2BExtractionRules
    from pathlib import Path
    skin = BetB2BSkinConfig.from_yaml(str(Path(__file__).resolve().parents[1] / "skins" / "linebet.yaml"))
    raw = {"teams": [], "sportId": 3, "gameShorts": [{
        "id": "g", "team1": "a", "team2": "b", "score1": 90, "score2": 80,
        "periods": [{"type": 18, "score1": 20, "score2": 18}, {"type": 4, "score1": 10}]}]}
    d = BetB2BExtractionRules.extract_h2h_data(raw)
    q1, ot = d.game_shorts[0].periods
    assert (q1.period_name, q1.home_score, q1.away_score) == ("QUARTER_1", 20, 18)
    assert (ot.period_name, ot.home_score, ot.away_score) == ("OVERTIME_1", 10, None)


def test_stored_basketball_h2h_periods_are_relabelled(conn):
    h2h = {"sport_id": 3, "teams": [], "game_shorts": [{
        "game_id": "g", "team1_id": "a", "team2_id": "b", "score1": 90, "score2": 80, "status": 3,
        "periods": [{"period_key": 18, "period_name": "1st quarter", "home_score": 20, "away_score": 18},
                    {"period_key": 4, "period_name": "4th period", "home_score": 10, "away_score": 2}]}]}
    store.persist_result(_result("2026-10-03T10:00:00+00:00", h2h=h2h), conn=conn)
    assert store.relabel_h2h_periods(conn) == 2
    assert store.relabel_h2h_periods(conn) == 0                      # idempotent
    names = sorted(r[0] for r in _q(conn, "SELECT period_name FROM h2h_period_scores"))
    assert names == ["OVERTIME_1", "QUARTER_1"]


def test_a_rescrape_does_not_double_the_h2h_history(conn):
    h2h = {"sport_id": 3, "teams": [], "game_shorts": [
        {"game_id": "g1", "team1_id": "a", "team2_id": "b", "score1": 90, "score2": 80, "status": 3,
         "periods": [{"period_key": 18, "period_name": "x", "home_score": 20, "away_score": 18}]}]}
    store.persist_result(_result("2026-10-03T10:00:00+00:00", h2h=h2h), conn=conn)
    store.persist_result(_result("2026-10-03T11:00:00+00:00", h2h=h2h), conn=conn)
    assert _q(conn, "SELECT COUNT(*) FROM h2h_games")[0][0] == 1
    assert _q(conn, "SELECT COUNT(*) FROM h2h_period_scores")[0][0] == 1
    # a fixture that has since been played is a different result: kept as the newer row
    played = {"sport_id": 3, "teams": [], "game_shorts": [
        {"game_id": "g1", "team1_id": "a", "team2_id": "b", "score1": 95, "score2": 70, "status": 3, "periods": []}]}
    store.persist_result(_result("2026-10-03T12:00:00+00:00", h2h=played), conn=conn)
    assert _q(conn, "SELECT COUNT(*) FROM h2h_games")[0][0] == 2


def test_dedupe_removes_existing_duplicates_and_their_periods(conn):
    store.persist_result(_result("2026-10-03T10:00:00+00:00"), conn=conn)
    run = store.begin_backfill_run(conn, "linebet", "x")
    for _ in range(3):   # simulate the old behaviour: same game stored three times
        if store._is_orm(conn):
            from sqlalchemy import text
            conn.execute(text("INSERT INTO h2h_games (run_id,event_id,skin,game_id,score1,score2,status,captured_at) "
                              "VALUES (:r,'E1','linebet','g',9,8,3,'2026-10-03 10:00:00')"), {"r": run})
            conn.commit()
        else:
            conn.execute("INSERT INTO h2h_games (run_id,event_id,skin,game_id,score1,score2,status,captured_at) "
                         "VALUES (?,'E1','linebet','g',9,8,3,'2026-10-03T10:00:00')", (run,))
            conn.commit()
    gid = _q(conn, "SELECT MIN(id) FROM h2h_games")[0][0]
    for suffix in (1, 2):
        _q_exec = ("INSERT INTO h2h_period_scores (h2h_game_id,event_id,period_key,period_name,home_score,away_score) "
                   "VALUES (%d,'E1',18,'x',1,1)" % gid)
        if store._is_orm(conn):
            from sqlalchemy import text
            conn.execute(text(_q_exec)); conn.commit()
        else:
            conn.execute(_q_exec); conn.commit()
    assert store.dedupe_h2h_games(conn) == 2
    assert _q(conn, "SELECT COUNT(*) FROM h2h_games")[0][0] == 1
    assert _q(conn, "SELECT COUNT(*) FROM h2h_period_scores")[0][0] == 0   # belonged to a removed copy
    assert store.dedupe_h2h_games(conn) == 0


# --------------------------------------------------------------------------- #
# Results pass: per-period scores, unresolved matches
# --------------------------------------------------------------------------- #
def test_finished_match_period_scores_are_stored_without_the_total_row(conn):
    store.persist_result(_result("2026-10-03T10:00:00+00:00"), conn=conn)
    run = store.begin_backfill_run(conn, "linebet", "results")
    periods = [{"type": 18, "title": "Quater1", "score1": 30, "score2": 10},
               {"type": 19, "title": "Quater2", "score1": 25, "score2": 21},
               {"type": 4, "title": "Overtime", "score1": 5, "score2": None},
               {"type": 0, "title": "Result", "score1": 60, "score2": 31}]
    assert store.record_period_results(conn, run, "E1", "linebet", periods) == 3
    rows = _q(conn, "SELECT period_key, period_name, home_score, away_score FROM period_scores ORDER BY period_key")
    assert rows == [(4, "OVERTIME_1", 5, None), (18, "QUARTER_1", 30, 10), (19, "QUARTER_2", 25, 21)]
    assert store.record_period_results(conn, run, "E1", "linebet", periods) == 0   # not stored twice


def test_a_match_the_source_never_resolves_is_given_up_on_and_marked(conn):
    old = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
    store.persist_result(_result("2026-10-03T10:00:00+00:00", start=old), conn=conn)
    assert store.events_needing_results(conn) == [("E1", None)]
    run = store.begin_backfill_run(conn, "linebet", "results")
    assert store.give_up_results(conn, run, "linebet") == ["E1"]
    assert store.events_needing_results(conn) == []                                  # no longer asked
    assert _q(conn, "SELECT result_status FROM events")[0][0] == -1
    assert _q(conn, "SELECT status FROM coverage WHERE dataset='result'") == [("not_offered",)]
    assert store.give_up_results(conn, run, "linebet") == []                         # idempotent


def test_a_recent_unresolved_match_is_still_asked(conn):
    recent = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    store.persist_result(_result("2026-10-03T10:00:00+00:00", start=recent), conn=conn)
    run = store.begin_backfill_run(conn, "linebet", "results")
    assert store.give_up_results(conn, run, "linebet") == []
    assert store.events_needing_results(conn) == [("E1", None)]


def test_result_backoff_skip_predicate():
    """Fresh matches are never throttled; the stale tail backs off by age-scaled
    window; only a recent ``not_offered`` probe throttles."""
    now = datetime.now(timezone.utc)
    fresh = now - timedelta(hours=12)      # inside the fresh window
    mid = now - timedelta(hours=48)        # 1-3 days -> hourly re-ask
    old = now - timedelta(days=5)          # >3 days -> few-hourly re-ask
    ago = lambda h: now - timedelta(hours=h)  # noqa: E731
    # fresh: asked every run even just after a no-data probe
    assert store._result_backoff_skip(fresh, "not_offered", ago(0.01), now) is False
    # 1-3 days: throttled within the hour, asked again after it
    assert store._result_backoff_skip(mid, "not_offered", ago(0.5), now) is True
    assert store._result_backoff_skip(mid, "not_offered", ago(2), now) is False
    # >3 days: throttled within ~6h, asked again after it
    assert store._result_backoff_skip(old, "not_offered", ago(2), now) is True
    assert store._result_backoff_skip(old, "not_offered", ago(7), now) is False
    # no probe, or a non-"no-data" status, never throttles a still-open match
    assert store._result_backoff_skip(old, None, None, now) is False
    assert store._result_backoff_skip(old, "offered", now, now) is False
    assert store._result_backoff_skip(None, "not_offered", now, now) is False


def test_results_pass_backs_off_a_stale_no_data_match(conn):
    """A finished match the source has no result for is asked once, then skipped
    for its backoff window, then asked again once the window passes."""
    old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    store.persist_result(_result("2026-10-03T10:00:00+00:00", start=old), conn=conn)
    assert store.events_needing_results(conn) == [("E1", None)]           # no probe yet -> asked
    run = store.begin_backfill_run(conn, "linebet", "results")
    assert store.record_results_no_data(conn, run, ["E1"], "linebet") == 1
    assert store.events_needing_results(conn) == []                        # just probed, >3d -> backed off
    stale_probe = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()
    store.record_results_no_data(conn, run, ["E1"], "linebet", at=stale_probe)
    assert store.events_needing_results(conn) == [("E1", None)]            # window passed -> asked again
    # still never marked given-up: it stays open (result_status NULL), unlike the 7-day path
    assert _q(conn, "SELECT result_status FROM events")[0][0] is None


def test_finished_matches_without_period_scores_are_queued_once(conn):
    store.persist_result(_result("2026-10-03T10:00:00+00:00"), conn=conn)
    assert store.events_missing_period_scores(conn) == []                    # not finished yet
    store.record_result(conn, "E1", stat_game_id="sg", score_home=90, score_away=80, winner=1,
                        status=3, at="2026-10-03T12:00:00+00:00")
    assert store.events_missing_period_scores(conn) == [("E1", "sg")]        # final score, no periods
    run = store.begin_backfill_run(conn, "linebet", "backfill_periods")
    store.record_period_results(conn, run, "E1", "linebet", [{"type": 18, "score1": 20, "score2": 18}])
    assert store.events_missing_period_scores(conn) == []                    # now has periods


def test_a_match_the_source_has_no_periods_for_is_marked_and_not_queued_again(conn):
    store.persist_result(_result("2026-10-03T10:00:00+00:00"), conn=conn)
    store.record_result(conn, "E1", score_home=90, score_away=80, winner=1, status=3,
                        at="2026-10-03T12:00:00+00:00")
    run = store.begin_backfill_run(conn, "linebet", "backfill_periods")
    assert store.record_period_results(conn, run, "E1", "linebet", []) == 0
    store.record_coverage(conn, run, "E1", "linebet", "result_periods", "not_offered")
    assert store.events_missing_period_scores(conn) == []


# --------------------------------------------------------------------------- #
# Probes the store already answers are not repeated
# --------------------------------------------------------------------------- #
def _seed_probe_events(conn):
    store.persist_result(_result("2026-10-03T10:00:00+00:00"), conn=conn)     # E1: no h2h, no stat id
    run = store.begin_backfill_run(conn, "linebet", "x")
    return run


def test_probe_state_reports_have_and_recent_none(conn, tmp_path, monkeypatch):
    run = _seed_probe_events(conn)
    path = None if store._is_orm(conn) else tmp_path / "odds.db"
    fresh = datetime.now(timezone.utc).isoformat()
    store.record_coverage(conn, run, "E1", "linebet", "h2h", "not_offered", at=fresh)
    have, none = store.probe_state(["E1", "E2"], path, "h2h")
    assert have == set() and none == {"E1"}                                   # source said none, recently
    old = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
    store.record_coverage(conn, run, "E1", "linebet", "h2h", "not_offered", at=old)   # latest row is old
    assert store.probe_state(["E1"], path, "h2h")[1] == set()                 # asked again after 24h
    store.record_result(conn, "E1", stat_game_id="sg")
    assert store.probe_state(["E1"], path, "stat_id")[0] == {"E1"}            # already has a stat id


def test_stat_id_backfill_queue_skips_events_the_source_answered_none_for(conn):
    run = _seed_probe_events(conn)
    assert store.events_missing_stat_id(conn) == ["E1"]
    store.record_coverage(conn, run, "E1", "linebet", "stat_id", "not_offered")
    assert store.events_missing_stat_id(conn) == []


@pytest.mark.asyncio
async def test_in_scrape_probes_skip_what_the_store_knows():
    s = _scraper(_Feed())
    known, none, new = _event(), _event(), _event()
    known.event_id, none.event_id, new.event_id = "10", "11", "12"
    s.probe_filter = lambda ds, ids: ({"10"}, {"11"})
    todo = s._apply_probe_filter("h2h", [known, none, new], "h2h_status")
    assert [e.event_id for e in todo] == ["12"]
    assert (known.h2h_status, none.h2h_status, new.h2h_status) == ("known", "none", None)
    s._finalize_coverage([known, none, new])
    st = [next(r for r in e.coverage if r["dataset"] == "h2h")["status"] for e in (known, none, new)]
    assert st == ["offered", "not_offered", "not_attempted"]                  # coverage stays truthful


# --------------------------------------------------------------------------- #
# Played-match statistics (team + player)
# --------------------------------------------------------------------------- #
_STAT_PAYLOAD = {
    "sportId": 3,
    "players": [{"id": "p1", "name": "Ann (X)"}, {"id": "p2", "name": "Bob (Y)"}],
    "entity": {
        "periodStatistic": [
            {"title": "Match", "periodType": 100, "groups": [
                {"groupTypeTitle": "Points", "periodStatistic": [
                    {"type": 61, "title": "Field goals scored", "val1": 31, "val2": 24, "isPercent": False},
                    {"type": 62, "title": "Field goals %", "val1": 48.4, "val2": 34.8, "isPercent": True}]}]},
            {"title": "quarter", "periodType": 18, "groups": [
                {"groupTypeTitle": "Other", "periodStatistic": [
                    {"type": 70, "title": "Fouls", "val1": 4, "val2": None, "isPercent": False}]}]}],
        "playerStatistic": {"tabs": [
            {"title": "Beta", "table": {"tableTitles": [{"id": 1, "valueCol": [
                {"id": 1, "title": "Player", "prompt": "Player"}, {"id": 2, "title": "Pts", "prompt": "Points"},
                {"id": 3, "title": "MP", "prompt": "Minutes played"}]}],
                "tableBody": [[{"id": 1, "valueCol": [{"id": 1, "competitorId": "p2"},
                                                      {"id": 2, "value": ["9"]}, {"id": 3, "value": ["19:57"]}]}]]}},
            {"title": "Alpha", "table": {"tableTitles": [{"id": 1, "valueCol": [
                {"id": 1, "title": "Player", "prompt": "Player"}, {"id": 2, "title": "Pts", "prompt": "Points"}]}],
                "tableBody": [[{"id": 1, "valueCol": [{"id": 1, "competitorId": "p1"}, {"id": 2, "value": ["12"]}]}]]}}]}}}


def test_match_stats_parser_keeps_what_the_source_reports():
    from src.sites.betb2b.extraction.rules import BetB2BExtractionRules
    out = BetB2BExtractionRules.extract_match_stats(_STAT_PAYLOAD)
    team = out["team"]
    assert (team[0]["period"], team[0]["stat_title"], team[0]["home_value"], team[0]["away_value"]) == \
        ("FULL_TIME", "Field goals scored", 31, 24)
    assert team[1]["is_percent"] is True
    assert (team[2]["period"], team[2]["away_value"]) == ("QUARTER_1", None)       # missing stays empty
    pl = out["players"]
    assert {(p["player_name"], p["stat_code"], p["stat_title"], p["value"]) for p in pl} == {
        ("Bob (Y)", "Pts", "Points", "9"), ("Bob (Y)", "MP", "Minutes played", "19:57"),
        ("Ann (X)", "Pts", "Points", "12")}
    assert BetB2BExtractionRules.extract_match_stats({"entity": {"periodStatistic": []}}) == {"team": [], "players": []}


def test_match_stats_are_stored_with_home_and_away_side(conn):
    from src.sites.betb2b.extraction.rules import BetB2BExtractionRules
    store.persist_result(_result("2026-10-03T10:00:00+00:00"), conn=conn)       # E1: Alpha vs Beta
    run = store.begin_backfill_run(conn, "linebet", "backfill_match_stats")
    parsed = BetB2BExtractionRules.extract_match_stats(_STAT_PAYLOAD)
    assert store.record_match_stats(conn, run, "E1", "linebet", parsed) == (3, 3)
    assert _q(conn, "SELECT period, stat_title, home_value, away_value FROM match_stats "
                    "WHERE stat_title = 'Field goals scored'") == [("FULL_TIME", "Field goals scored", 31.0, 24.0)]
    sides = dict(_q(conn, "SELECT player_name, side FROM player_stats WHERE stat_code = 'Pts'"))
    assert sides == {"Ann (X)": "HOME", "Bob (Y)": "AWAY"}        # matched by team name, not tab order


def test_finished_matches_without_statistics_are_queued_then_remembered(conn):
    store.persist_result(_result("2026-10-03T10:00:00+00:00", start=(datetime.now(timezone.utc)
                                                                      - timedelta(days=1)).isoformat()), conn=conn)
    assert store.events_missing_match_stats(conn) == []                           # not finished
    store.record_result(conn, "E1", stat_game_id="sg", score_home=9, score_away=8, winner=1, status=3,
                        at="2026-10-03T12:00:00+00:00")
    assert store.events_missing_match_stats(conn) == [("E1", "sg")]
    run = store.begin_backfill_run(conn, "linebet", "backfill_match_stats")
    store.record_coverage(conn, run, "E1", "linebet", "match_stats", "not_offered",
                          at=datetime.now(timezone.utc).isoformat())
    assert store.events_missing_match_stats(conn) == []                           # source had none: wait 24h
    store.record_match_stats(conn, run, "E1", "linebet", {"team": [{"period": "FULL_TIME", "stat_title": "x",
                                                                    "home_value": 1, "away_value": 2}], "players": []})
    store.record_coverage(conn, run, "E1", "linebet", "match_stats", "offered")
    assert store.events_missing_match_stats(conn) == []                           # stored


@pytest.mark.asyncio
async def test_backfills_run_even_when_no_match_is_newly_due(tmp_path, monkeypatch):
    """The statistics/period backfills used to be skipped whenever the results pass had nothing pending."""
    from types import SimpleNamespace
    from src.sites.betb2b.cli.main import _update_results
    from src.sites.betb2b.extraction.rules import BetB2BExtractionRules
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("BETB2B_STORE_MODE", "local")
    db = str(tmp_path / "o.db")
    c = store.init_db(db)
    store.persist_result(_result("2026-10-03T10:00:00+00:00", start=(datetime.now(timezone.utc)
                                                                      - timedelta(days=1)).isoformat()), conn=c)
    store.record_result(c, "E1", stat_game_id="sg", score_home=9, score_away=8, winner=1, status=3,
                        at="2026-10-03T12:00:00+00:00")
    c.close()
    parsed = BetB2BExtractionRules.extract_match_stats(_STAT_PAYLOAD)

    class _Scraper:
        concurrency = 2
        async def fetch_result(self, ident): return None
        async def fetch_result_checked(self, ident): return {"periods": [{"type": 18, "score1": 1, "score2": 2}]}, False
        async def fetch_match_stats_checked(self, ident): return parsed, False

    await _update_results(_Scraper(), db, "linebet")
    c = store.init_db(db)
    assert c.execute("SELECT COUNT(*) FROM match_stats").fetchone()[0] == 3
    assert c.execute("SELECT COUNT(*) FROM period_scores").fetchone()[0] == 1


def test_a_match_with_only_player_statistics_is_not_asked_again(conn):
    store.persist_result(_result("2026-10-03T10:00:00+00:00", start=(datetime.now(timezone.utc)
                                                                      - timedelta(days=1)).isoformat()), conn=conn)
    store.record_result(conn, "E1", stat_game_id="sg", score_home=9, score_away=8, winner=1, status=3,
                        at="2026-10-03T12:00:00+00:00")
    assert store.events_missing_match_stats(conn) == [("E1", "sg")]
    run = store.begin_backfill_run(conn, "linebet", "backfill_match_stats")
    # the source gave a player table but no team periods: 0 team rows, some player rows
    assert store.record_match_stats(conn, run, "E1", "linebet",
                                    {"team": [], "players": [{"team_title": "Alpha", "tab_index": 0, "player_id": "p1",
                                                              "stat_code": "Pts", "value": "9"}]}) == (0, 1)
    assert store.events_missing_match_stats(conn) == []             # player rows alone end the queue
    # ...and the coverage marker does too, even if the rows were pruned
    run2 = store.begin_backfill_run(conn, "linebet", "x")
    store.record_coverage(conn, run2, "E1", "linebet", "match_stats", "offered")
    assert store.events_missing_match_stats(conn) == []


# --------------------------------------------------------------------------- #
# Live-score promotion: results the statisticfeed never resolves (minor leagues)
# --------------------------------------------------------------------------- #
def _live_result(at, *, start, score_home, score_away, status="live", is_live=True, period=None):
    """A live-board scrape of one event carrying a live score (so persist records an
    ``event_states`` row with that score). ``period`` is the live period label (the board
    shows "Game finished" for an ended match)."""
    return {
        "skin": "linebet", "action": "list_live", "url": "u", "extracted_at": at,
        "success": True, "event_count": 1, "events": [{
            "event_id": "E1", "sport": "basketball", "sport_id": 3, "competition": "L",
            "league_id": 1, "home": "Alpha", "away": "Beta", "start_time": start,
            "is_live": is_live, "status": status, "period": period,
            "score_home": score_home, "score_away": score_away,
            "markets": [],
        }],
    }


def _giveup(conn):
    """statisticfeed has already answered 'no result' for E1 (a not_offered marker)."""
    run = store.begin_backfill_run(conn, "linebet", "results")
    store.record_results_no_data(conn, run, ["E1"], "linebet")


def test_promote_live_results_scores_a_finished_minor_league_game(conn):
    """A finished game statisticfeed won't resolve, seen live, gets its last live
    score promoted to a final result with a result_live coverage row."""
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    store.persist_result(_live_result("2026-10-03T12:00:00+00:00", start=old,
                                      score_home=88, score_away=77), conn=conn)
    _giveup(conn)                                                   # statisticfeed: no result
    assert store.promote_live_results(conn, "linebet", currently_live_ids=set()) == 1
    row = _q(conn, "SELECT result_status, final_score_home, final_score_away, winner FROM events")[0]
    assert row == (3, 88, 77, 1)
    cov = _q(conn, "SELECT status FROM coverage WHERE dataset='result' AND status='result_live'")
    assert cov == [("result_live",)]
    # idempotent: already scored, nothing more to promote
    assert store.promote_live_results(conn, "linebet", currently_live_ids=set()) == 0


def test_promote_live_results_needs_statisticfeed_to_have_given_up(conn):
    """Without a not_offered marker (statisticfeed may still resolve it), the live
    score is NOT promoted — the authoritative feed is never pre-empted."""
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    store.persist_result(_live_result("2026-10-03T12:00:00+00:00", start=old,
                                      score_home=88, score_away=77), conn=conn)
    assert store.promote_live_results(conn, "linebet", currently_live_ids=set()) == 0
    assert _q(conn, "SELECT result_status FROM events")[0][0] is None


def test_promote_live_results_skips_a_still_playing_game(conn):
    """A game still on the live board (in currently_live_ids) and NOT labelled finished is
    not promoted even if it is old and marked not_offered — it has not finished."""
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    store.persist_result(_live_result("2026-10-03T12:00:00+00:00", start=old,
                                      score_home=50, score_away=48, period="3rd quarter"), conn=conn)
    _giveup(conn)
    assert store.promote_live_results(conn, "linebet", currently_live_ids={"E1"}) == 0
    assert _q(conn, "SELECT result_status FROM events")[0][0] is None


def test_promote_live_results_uses_a_game_finished_snapshot_even_while_listed(conn):
    """When the live board labels the period 'Game finished', the score is final — promote it
    immediately, without waiting for the game to drop off the board (currently_live_ids)."""
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    store.persist_result(_live_result("2026-10-03T12:00:00+00:00", start=old,
                                      score_home=99, score_away=90, period="Game finished"), conn=conn)
    _giveup(conn)
    assert store.promote_live_results(conn, "linebet", currently_live_ids={"E1"}) == 1
    assert _q(conn, "SELECT result_status, final_score_home, final_score_away FROM events")[0] == (3, 99, 90)


def test_promote_live_results_skips_when_no_live_score_was_captured(conn):
    """A game never seen live (prematch only, no live event_states score) cannot be
    promoted — there is no score to promote."""
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    store.persist_result(_result("2026-10-03T12:00:00+00:00", start=old), conn=conn)
    _giveup(conn)
    assert store.promote_live_results(conn, "linebet", currently_live_ids=set()) == 0
    assert _q(conn, "SELECT result_status FROM events")[0][0] is None


class _FakeLiveScraper:
    """Returns a canned list_live scrape dict — exercises the CLI capture glue
    (keys, persist, promote) without a network."""
    def __init__(self, result):
        self._result = result
        self.skin = SimpleNamespace(base_url="u", features={"h2h": True, "stats": True, "stat_ids": True})

    async def scrape(self, *, action):
        return self._result


def test_capture_live_results_cli_persists_the_score_then_promotes_on_finish(tmp_path, monkeypatch):
    """End-to-end CLI glue: a live pass records the score; once statisticfeed gives up
    and the game drops off the live board, the next pass promotes the captured score."""
    import asyncio
    monkeypatch.delenv("DATABASE_URL", raising=False)
    from src.sites.betb2b.cli.main import _capture_live_results
    db = str(tmp_path / "odds.db")
    old = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    live = _FakeLiveScraper(_live_result("2026-10-03T12:00:00+00:00", start=old,
                                         score_home=91, score_away=85))
    # 1st pass: game still live → score captured, nothing to promote yet
    asyncio.run(_capture_live_results(live, db, "linebet"))
    conn = store.init_db(db)
    assert _q(conn, "SELECT result_status FROM events")[0][0] is None
    run = store.begin_backfill_run(conn, "linebet", "results")
    store.record_results_no_data(conn, run, ["E1"], "linebet")          # statisticfeed: no result
    conn.close()
    # 2nd pass: game has ended → off the live board → promote the last live score
    gone = _FakeLiveScraper({"skin": "linebet", "action": "list_live", "url": "u",
                             "extracted_at": "2026-10-03T15:00:00+00:00", "success": True,
                             "event_count": 0, "events": []})
    asyncio.run(_capture_live_results(gone, db, "linebet"))
    conn = store.init_db(db)
    assert _q(conn, "SELECT result_status, final_score_home, final_score_away FROM events")[0] == (3, 91, 85)
    conn.close()
