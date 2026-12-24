"""SQLite store for BetB2B scrape results — the full match model, not just odds.

One database for all of betb2b (``skin`` is a column, never a separate DB). The
match universe (sports, countries, leagues, teams, events, markets) is shared
across skins — every skin reports the same backend ``event_id`` (verified
Session 25) — so those are **dimension** tables with no ``skin`` column, UPSERT-ed
to one row per real entity. Everything a *skin observed at a moment* (scores,
odds, period breakdowns, H2H, stats) is a **fact** table carrying ``skin`` +
``captured_at``, appended as a time-series.

Schema (revised):

  dimensions          facts (skin-scoped, time-series)
  ----------          -------------------------------
  sports              scrape_runs      one row per persist_result()
  countries           event_states     status/score/minute/period per run
  leagues             period_scores    per-quarter breakdown per run
  teams               odds_snapshots   one price per selection per run
  events              h2h_games        historical head-to-head matches
  markets             statistics       flattened stat rows

Input is the plain ``BetB2BScrapeResult.to_dict()`` dict, so it works on live
scrapes and on saved JSON alike. SQLite first (stdlib, one file); the schema is
Postgres-portable (TEXT/INTEGER/REAL, ISO-8601 timestamps, explicit FKs).
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .data_quality import (
    RESULT_STATUS_VOID, match_event_teams, placeholder_flag, prepare_h2h_games, removed_selections,
)
from .labels import classify


def _is_orm(conn: Any) -> bool:
    """A non-sqlite3 connection means the ORM/Postgres path."""
    return conn is not None and not isinstance(conn, sqlite3.Connection)


@contextlib.contextmanager
def batched(conn: Any):
    """Run a write loop as ONE transaction on the remote (ORM) store.

    Every ``record_*`` helper commits after each row — a network round-trip (plus a
    server-side flush) per event against a hosted Postgres, which is what made the
    backfill passes pause for a minute apiece. Inside this block those commits are
    deferred to a single commit at the end, and team/country lookups are memoised.
    Rolls back as a unit if the block raises. A no-op on local SQLite (cheap commits)."""
    if not _is_orm(conn):
        yield conn
        return
    real_commit = conn.commit
    conn.commit = lambda: None                 # instance attribute shadows the method
    conn.info["dim_cache"] = {}
    try:
        yield conn
    except BaseException:
        del conn.commit
        conn.info.pop("dim_cache", None)
        conn.rollback()
        raise
    else:
        del conn.commit
        conn.info.pop("dim_cache", None)
        real_commit()


# --------------------------------------------------------------------------- #
# Store mode — the env-only environment switch
# --------------------------------------------------------------------------- #
STORE_MODE_ENV = "BETB2B_STORE_MODE"
_STORE_MODES = ("auto", "local", "mirror", "remote")


def store_mode() -> str:
    """Where the store's writes should land, from ``BETB2B_STORE_MODE``:

    * ``auto`` (unset/empty — the default): the historical behaviour —
      ``DATABASE_URL`` decides (set → hosted Postgres with the local fallback;
      unset → plain local SQLite).
    * ``local``: run purely on this machine. ``DATABASE_URL`` is ignored and
      never probed; the store is the local SQLite file (``BETB2B_DB_PATH``,
      default ``data/betb2b/odds.db``). Nothing syncs back to the hosted
      store automatically.
    * ``mirror``: the hosted primary is known-unavailable (e.g. paused or
      over-quota). Every write goes to the local fallback mirror + replay
      outbox IMMEDIATELY — no doomed connect attempt first. When the primary
      becomes reachable again (probed after fallback writes), the outbox
      drains into it. Requires ``DATABASE_URL`` (the replay target).
    * ``remote``: strict hosted mode — fail fast if ``DATABASE_URL`` is
      missing instead of silently scraping into a local file nobody will
      sync. Fallback stays armed for transient primary failures.

    An unrecognised value raises — a typo'd switch must not silently pick a
    data destination."""
    raw = (os.environ.get(STORE_MODE_ENV) or "auto").strip().lower()
    if raw not in _STORE_MODES:
        raise ValueError(
            f"{STORE_MODE_ENV}={raw!r} is not one of {_STORE_MODES}")
    return raw


def _fallback_after_write(kind: str, payload: Dict[str, Any]) -> None:
    """Post-write hook (store_fallback): queue the write for replay while in
    fallback mode, and run the recovery cycle. Never raises — the write already
    succeeded, and a fallback problem must not mask that."""
    try:
        from . import store_fallback
        store_fallback.after_write(kind, payload)
    except Exception:  # noqa: BLE001
        logger.exception("fallback post-write hook failed (kind=%s)", kind)


def is_read_only_error(exc: BaseException | None) -> bool:
    """True if ``exc`` (or a wrapped cause) is a Postgres read-only-transaction
    error — SQLSTATE ``25006`` (``read_only_sql_transaction``).

    This is how a WRITE fails when Supabase restricts an over-quota project to
    read-only — the same condition their HTTP/REST layer surfaces as **402**.
    (The scraper writes over a direct Postgres connection, so it sees 25006, not
    402; if a supabase-js/PostgREST write path is ever added, treat 402 the same
    way here.) Detecting it lets writers back off gracefully instead of
    hammering the DB with doomed INSERTs.
    """
    seen: set[int] = set()
    e: BaseException | None = exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        sqlstate = getattr(e, "sqlstate", None) or getattr(e, "pgcode", None)
        if sqlstate == "25006":
            return True
        msg = str(e).lower()
        if "read-only transaction" in msg or "read only transaction" in msg:
            return True
        e = getattr(e, "orig", None) or e.__cause__ or e.__context__
    return False


logger = logging.getLogger(__name__)

__all__ = [
    "init_db",
    "reset_all",
    "mark_superseded",
    "resolve_canonical",
    "mark_alternative",
    "repair_data_quality",
    "is_read_only_error",
    "persist_result",
    "latest_odds",
    "line_movement",
    "cross_skin_odds",
    "counts",
    "db_bytes",
    "prune_expired",
    "prune_counts",
    "truncate_facts",
]

PathLike = str | Path

SCHEMA = """
-- ------------------------------------------------------------------ --
-- Dimensions (skin-agnostic — one row per real entity, UPSERT-ed)     --
-- ------------------------------------------------------------------ --
CREATE TABLE IF NOT EXISTS sports (
    sport_id  INTEGER PRIMARY KEY,          -- the backend SI (3=basketball)
    name      TEXT,
    slug      TEXT
);

CREATE TABLE IF NOT EXISTS countries (
    country_id  INTEGER PRIMARY KEY,        -- surrogate
    name        TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS leagues (
    league_id   INTEGER PRIMARY KEY,        -- the backend LI
    name        TEXT,
    sport_id    INTEGER REFERENCES sports(sport_id),
    country_id  INTEGER REFERENCES countries(country_id)
);

CREATE TABLE IF NOT EXISTS teams (
    team_id         INTEGER PRIMARY KEY,    -- surrogate
    backend_id      TEXT UNIQUE,            -- the h2h hash id when known
    name            TEXT NOT NULL,
    sport_id        INTEGER REFERENCES sports(sport_id),
    country_id      INTEGER REFERENCES countries(country_id),
    feed_id         INTEGER,                -- O1I/O2I — LineFeed numeric team id
    image           TEXT,                   -- O1IMG/O2IMG[0] — crest filename
    feed_country_id INTEGER,                -- O1C/O2C — feed country id
    UNIQUE(name, sport_id)
);

CREATE TABLE IF NOT EXISTS events (
    event_id      TEXT PRIMARY KEY,         -- the backend event id (shared across skins)
    sport_id      INTEGER REFERENCES sports(sport_id),
    league_id     INTEGER REFERENCES leagues(league_id),
    country_id    INTEGER REFERENCES countries(country_id),
    home_team_id  INTEGER REFERENCES teams(team_id),
    away_team_id  INTEGER REFERENCES teams(team_id),
    home_name     TEXT,                     -- denormalized for convenience
    away_name     TEXT,
    start_time    TEXT,
    venue         TEXT,                     -- MIO.Loc — arena/venue
    stage         TEXT,                     -- MIO.TSt — tournament stage
    first_seen    TEXT,
    last_seen     TEXT,
    stat_game_id       TEXT,                -- statisticfeed entity.id
    final_score_home   INTEGER,             -- results pass: entity.score1
    final_score_away   INTEGER,             -- entity.score2
    winner             INTEGER,             -- entity.winner (1=home/2=away/0=none)
    result_status      INTEGER,             -- entity.status (3=finished)
    result_captured_at TEXT,
    superseded_by      TEXT,                -- re-listed under a newer id (same teams+start+league)
    canonical_event_id TEXT,                -- the final id of this game after following superseded_by (itself if never replaced)
    is_alternative     INTEGER NOT NULL DEFAULT 0  -- simulated "<League>. Alternative Matches" (no result ever)
);

CREATE TABLE IF NOT EXISTS markets (
    market_id    INTEGER PRIMARY KEY,       -- surrogate
    name         TEXT,
    market_type  TEXT,
    raw_g        INTEGER
);

-- Named sub-games (SG[]): per-period/per-stat market groups. Dimension.
CREATE TABLE IF NOT EXISTS sub_games (
    sub_game_id   TEXT PRIMARY KEY,         -- shared across skins
    event_id      TEXT NOT NULL REFERENCES events(event_id),
    name          TEXT,                     -- SG.TG (stat name)
    period        TEXT,                     -- SG.PN (period name)
    period_index  INTEGER,                  -- SG.P
    market_count  INTEGER,                  -- SG.EC
    sport_id      INTEGER,                  -- SG.SI
    first_seen    TEXT,
    last_seen     TEXT
);

-- ------------------------------------------------------------------ --
-- Facts (skin-scoped time-series, append-only)                        --
-- ------------------------------------------------------------------ --
CREATE TABLE IF NOT EXISTS scrape_runs (
    run_id            INTEGER PRIMARY KEY,
    skin              TEXT NOT NULL,
    action            TEXT,
    sport             TEXT,
    url               TEXT,
    extracted_at      TEXT NOT NULL,
    duration_seconds  REAL,
    event_count       INTEGER,
    success           INTEGER,
    error             TEXT,
    template_version  TEXT
);

CREATE TABLE IF NOT EXISTS event_states (
    state_id        INTEGER PRIMARY KEY,
    run_id          INTEGER NOT NULL REFERENCES scrape_runs(run_id),
    event_id        TEXT NOT NULL REFERENCES events(event_id),
    skin            TEXT NOT NULL,
    status          TEXT,
    is_live         INTEGER,
    score_home      INTEGER,
    score_away      INTEGER,
    minute          INTEGER,
    period          TEXT,
    time_remaining  TEXT,
    wp_home         REAL,                   -- WP.P1 — win probability home
    wp_away         REAL,                   -- WP.P2 — win probability away
    captured_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS period_scores (
    id           INTEGER PRIMARY KEY,
    run_id       INTEGER NOT NULL REFERENCES scrape_runs(run_id),
    event_id     TEXT NOT NULL REFERENCES events(event_id),
    skin         TEXT NOT NULL,
    period_key   INTEGER,
    period_name  TEXT,
    home_score   INTEGER,
    away_score   INTEGER,
    captured_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS odds_snapshots (
    snap_id         INTEGER PRIMARY KEY,
    run_id          INTEGER NOT NULL REFERENCES scrape_runs(run_id),
    event_id        TEXT NOT NULL REFERENCES events(event_id),
    skin            TEXT NOT NULL,
    market_id       INTEGER REFERENCES markets(market_id),
    selection_name  TEXT,
    line            REAL,
    price           REAL NOT NULL,
    is_suspended    INTEGER,
    raw_t           INTEGER,
    scope           TEXT DEFAULT 'FULL_MATCH',
    captured_at     TEXT NOT NULL,
    subject         TEXT,                   -- MATCH | HOME_TEAM | AWAY_TEAM (totals ladders only)
    period          TEXT                    -- FULL_TIME | HALF_n | QUARTER_n | PERIOD_n
);

-- What we asked the source for and what it said, per event: one row per dataset
-- (totals by subject x period; h2h) and status offered | not_offered |
-- not_attempted | fetch_failed. Stored on change only, so a gap says whether the
-- source lacks the data or we never looked.
CREATE TABLE IF NOT EXISTS match_stats (
    id           INTEGER PRIMARY KEY,
    run_id       INTEGER NOT NULL REFERENCES scrape_runs(run_id),
    event_id     TEXT NOT NULL REFERENCES events(event_id),
    skin         TEXT NOT NULL,
    period       TEXT,
    period_key   INTEGER,
    group_title  TEXT,
    stat_type    INTEGER,
    stat_title   TEXT,
    home_value   REAL,
    away_value   REAL,
    is_percent   INTEGER,
    captured_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_match_stats_event ON match_stats(event_id);

CREATE TABLE IF NOT EXISTS player_stats (
    id           INTEGER PRIMARY KEY,
    run_id       INTEGER NOT NULL REFERENCES scrape_runs(run_id),
    event_id     TEXT NOT NULL REFERENCES events(event_id),
    skin         TEXT NOT NULL,
    side         TEXT,
    team_title   TEXT,
    player_id    TEXT,
    player_name  TEXT,
    stat_code    TEXT,
    stat_title   TEXT,
    value        TEXT,
    captured_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_player_stats_event ON player_stats(event_id);

CREATE TABLE IF NOT EXISTS coverage (
    id           INTEGER PRIMARY KEY,
    run_id       INTEGER NOT NULL REFERENCES scrape_runs(run_id),
    event_id     TEXT NOT NULL REFERENCES events(event_id),
    skin         TEXT NOT NULL,
    dataset      TEXT NOT NULL,
    subject      TEXT,
    period       TEXT,
    status       TEXT NOT NULL,
    captured_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_coverage_event ON coverage(event_id, dataset, subject, period, id);

CREATE TABLE IF NOT EXISTS h2h_games (
    id                 INTEGER PRIMARY KEY,
    run_id             INTEGER NOT NULL REFERENCES scrape_runs(run_id),
    event_id           TEXT NOT NULL REFERENCES events(event_id),
    skin               TEXT NOT NULL,
    game_id            TEXT,
    sport_id           INTEGER,
    team1_backend_id   TEXT,
    team2_backend_id   TEXT,
    date_start         TEXT,
    score1             INTEGER,
    score2             INTEGER,
    sub_score1         INTEGER,
    sub_score2         INTEGER,
    winner             INTEGER,
    status             INTEGER,
    captured_at        TEXT NOT NULL,
    kind               TEXT,                -- h2h | team1_form | team2_form | unmapped
    result_flag        TEXT                 -- NULL | no_score | forfeit (scores are NULL then)
);

-- A second backend id a team is seen under -> its canonical teams.backend_id.
CREATE TABLE IF NOT EXISTS team_aliases (
    alias_backend_id TEXT PRIMARY KEY,
    backend_id       TEXT NOT NULL,
    source           TEXT
);

-- Per-quarter breakdown of a historical H2H game — the raw material for
-- scoped ingestion (QUARTER_n / FIRST_HALF / SECOND_HALF H2H scores). The
-- feed's game_shorts[].periods[] carries this; the pipeline needs H2H scores
-- that match the prediction scope.
CREATE TABLE IF NOT EXISTS h2h_period_scores (
    id           INTEGER PRIMARY KEY,
    h2h_game_id  INTEGER NOT NULL REFERENCES h2h_games(id),
    event_id     TEXT,
    period_key   INTEGER,
    period_name  TEXT,
    home_score   INTEGER,
    away_score   INTEGER
);

CREATE TABLE IF NOT EXISTS statistics (
    id           INTEGER PRIMARY KEY,
    run_id       INTEGER NOT NULL REFERENCES scrape_runs(run_id),
    event_id     TEXT NOT NULL REFERENCES events(event_id),
    skin         TEXT NOT NULL,
    name         TEXT,
    value        TEXT,
    captured_at  TEXT NOT NULL
);

-- Control plane: remote scrape jobs (triggered via the API). Not a scrape
-- fact — this is the job queue/status the control API reads and writes.
CREATE TABLE IF NOT EXISTS scraper_jobs (
    job_id        INTEGER PRIMARY KEY,
    skin          TEXT NOT NULL,        -- one skin, or comma-list
    sport         TEXT,
    action        TEXT NOT NULL,        -- list_live / list_prematch / list_all / ...
    subgames      INTEGER DEFAULT 0,
    count         INTEGER,
    status        TEXT NOT NULL,        -- queued | running | succeeded | failed | cancelled
    phase         TEXT,                 -- live sub-status while running (for progress UIs)
    created_at    TEXT NOT NULL,
    started_at    TEXT,
    finished_at   TEXT,
    run_id        INTEGER,              -- the scrape_runs row this produced (if any)
    event_count   INTEGER,
    error         TEXT,
    created_by    TEXT                  -- optional caller label
);

CREATE INDEX IF NOT EXISTS ix_events_league   ON events(league_id);
CREATE INDEX IF NOT EXISTS ix_events_sport     ON events(sport_id);
CREATE INDEX IF NOT EXISTS ix_jobs_status      ON scraper_jobs(status, created_at);
CREATE INDEX IF NOT EXISTS ix_states_event     ON event_states(event_id, captured_at);
CREATE INDEX IF NOT EXISTS ix_periods_event    ON period_scores(event_id, captured_at);
CREATE INDEX IF NOT EXISTS ix_odds_event       ON odds_snapshots(event_id, skin, captured_at);
CREATE INDEX IF NOT EXISTS ix_odds_market      ON odds_snapshots(event_id, skin, market_id, selection_name, captured_at);
CREATE INDEX IF NOT EXISTS ix_h2h_event        ON h2h_games(event_id);
CREATE INDEX IF NOT EXISTS ix_sub_games_event  ON sub_games(event_id);

-- Writes queued while the primary store was unavailable, replayed FIFO when it
-- recovers. Only the fallback path (store_fallback) reads/writes it; it stays
-- empty in normal operation.
CREATE TABLE IF NOT EXISTS fallback_outbox (
    seq        INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,           -- 'persist' (scrape result) | 'result' (match result)
    payload    TEXT NOT NULL,           -- JSON
    created_at TEXT NOT NULL
);
"""


def _connect_sqlite(path: PathLike):
    """Open a local SQLite store connection (schema ensured). Shared by local
    mode and the fallback mirror (store_fallback)."""
    p = Path(path)
    if p.parent and not p.parent.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    _ensure_columns(conn)
    conn.commit()
    return conn


def init_db(path: PathLike | None = None):
    """Open the store + ensure the schema. Returns a sqlite3 connection, OR a
    SQLAlchemy connection when ``DATABASE_URL`` is set (deployed: Supabase).

    ``BETB2B_STORE_MODE`` overrides the choice (see :func:`store_mode`):
    ``local`` forces the local SQLite file, ``mirror`` goes to the fallback
    mirror + outbox from the first write, ``remote`` requires ``DATABASE_URL``.

    If the remote store can't be reached (connection-class failure), fallback
    mode hands back the local mirror instead — writes then continue locally and
    replay later (store_fallback)."""
    mode = store_mode()  # raises on an unrecognised value
    if mode == "local":
        return _connect_sqlite(path)
    if mode == "mirror":
        from . import store_fallback
        store_fallback.force_active(STORE_MODE_ENV, path)
        return store_fallback.mirror_connect(path)
    if not os.environ.get("DATABASE_URL"):
        if mode == "remote":
            raise RuntimeError(
                f"{STORE_MODE_ENV}=remote requires DATABASE_URL (the hosted store) — "
                "unset, so this process would write to a local file nobody replays")
        return _connect_sqlite(path)
    from . import store_fallback, store_orm
    if store_fallback.active():
        # Fallback mode: the store IS local until a probe proves the
        # primary writable again (no doomed write attempts per pass).
        return store_fallback.mirror_connect(path)
    try:
        return store_orm.connect()
    except Exception as exc:  # noqa: BLE001
        if store_fallback.recover_connect_failure(exc, path):
            return store_fallback.mirror_connect(path)
        raise


# Additive columns introduced after the initial schema. `CREATE TABLE IF NOT
# EXISTS` never alters an existing table, so backfill any missing column on
# open (idempotent — SQLite has no `ADD COLUMN IF NOT EXISTS`).
_ADDED_COLUMNS = [
    ("teams", "feed_id", "INTEGER"),
    ("teams", "image", "TEXT"),
    ("teams", "feed_country_id", "INTEGER"),
    ("events", "venue", "TEXT"),
    ("events", "stage", "TEXT"),
    ("event_states", "wp_home", "REAL"),
    ("event_states", "wp_away", "REAL"),
    ("scraper_jobs", "phase", "TEXT"),
    ("events", "stat_game_id", "TEXT"),
    ("events", "final_score_home", "INTEGER"),
    ("events", "final_score_away", "INTEGER"),
    ("events", "winner", "INTEGER"),
    ("events", "result_status", "INTEGER"),
    ("events", "result_captured_at", "TEXT"),
    ("events", "superseded_by", "TEXT"),
    ("events", "is_alternative", "INTEGER NOT NULL DEFAULT 0"),
    ("events", "canonical_event_id", "TEXT"),
    ("odds_snapshots", "subject", "TEXT"),
    ("odds_snapshots", "period", "TEXT"),
    # 3-state (+peak) collapse: instead of a tick row per price change, keep a
    # bounded set of rows per selection — one each for open/current/final/peak,
    # deduped on (event_id, skin, sel_key, state). Legacy rows carry NULL here.
    ("odds_snapshots", "state", "TEXT"),
    ("odds_snapshots", "sel_key", "TEXT"),
    ("h2h_games", "kind", "TEXT"),
    ("h2h_games", "result_flag", "TEXT"),
]


def _ensure_columns(conn: sqlite3.Connection) -> None:
    for table, column, coltype in _ADDED_COLUMNS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")
    # Dedup target for the odds 3-state (+peak) collapse. Created after the
    # columns exist (legacy rows keep sel_key/state NULL — NULLs are distinct in
    # a unique index on both SQLite and Postgres, so they never collide).
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_odds_state "
        "ON odds_snapshots(event_id, skin, sel_key, state)")


def resolve_team_aliases(conn) -> int:
    """Learn the second backend ids a team is seen under; returns aliases added.

    The same real game is listed in several events' H2H, once under each team's
    id of the moment. An id that is not any team's ``backend_id`` is an alias of
    team T when a game with that id matches a game of T on date, opponent id and
    score, and every such match names the same T. Nothing else is inferred — an
    id that matches no known game stays unmapped."""
    known = {str(r[0]) for r in _run_sql(
        conn, "SELECT backend_id FROM teams WHERE backend_id IS NOT NULL", {}).fetchall()}
    aliases = load_team_aliases(conn)
    games = _run_sql(conn, "SELECT team1_backend_id, team2_backend_id, date_start, score1, score2 "
                           "FROM h2h_games WHERE date_start IS NOT NULL AND score1 IS NOT NULL "
                           "AND score2 IS NOT NULL AND team1_backend_id IS NOT NULL "
                           "AND team2_backend_id IS NOT NULL", {}).fetchall()
    sides = []      # (team id, opponent id, date, own score, opponent score), both orientations
    for t1, t2, d, s1, s2 in games:
        sides.append((str(t1), str(t2), str(d), s1, s2))
        sides.append((str(t2), str(t1), str(d), s2, s1))
    by_game: Dict[tuple, set] = {}
    for tid, opp, d, own, other in sides:
        if tid in known:
            by_game.setdefault((opp, d, own, other), set()).add(tid)
    votes: Dict[str, set] = {}
    for tid, opp, d, own, other in sides:
        if tid in known or tid in aliases:
            continue
        for cand in by_game.get((opp, d, own, other), ()):
            if cand != opp:
                votes.setdefault(tid, set()).add(cand)
    added = 0
    for alias, cands in votes.items():
        if len(cands) != 1:
            continue          # ambiguous: leave unmapped
        _run_sql(conn, "INSERT INTO team_aliases (alias_backend_id, backend_id, source) "
                       "VALUES (:a, :b, 'h2h_game_match')", {"a": alias, "b": next(iter(cands))})
        added += 1
    conn.commit()
    return added


def reclassify_h2h_kinds(conn) -> int:
    """Recompute ``h2h_games.kind`` for stored rows (event teams + aliases); returns rows changed."""
    from .data_quality import h2h_kind
    aliases = load_team_aliases(conn)
    rows = _run_sql(
        conn, "SELECT h.id, h.team1_backend_id, h.team2_backend_id, h.kind, th.backend_id, ta.backend_id "
              "FROM h2h_games h JOIN events e ON e.event_id = h.event_id "
              "LEFT JOIN teams th ON th.team_id = e.home_team_id "
              "LEFT JOIN teams ta ON ta.team_id = e.away_team_id", {}).fetchall()
    by_kind: Dict[str, List[int]] = {}
    for hid, t1, t2, cur, a, b in rows:
        kind = h2h_kind(t1, t2, a, b, aliases)
        if kind != cur:
            by_kind.setdefault(kind, []).append(int(hid))
    changed = 0
    for kind, ids in by_kind.items():
        for i in range(0, len(ids), 400):
            chunk = ",".join(str(x) for x in ids[i:i + 400])       # ints from the database itself
            _run_sql(conn, f"UPDATE h2h_games SET kind = :k WHERE id IN ({chunk})", {"k": kind})
        changed += len(ids)
    conn.commit()
    return changed


def repair_data_quality(conn) -> Dict[str, int]:
    """One-off cleanup of rows stored before the data-quality rules (``data_quality.py``)
    existed: duplicate games, placeholder scores, 0-0 period rows, voided results,
    team aliases and the ``kind`` of every H2H row. Idempotent; returns counts."""
    out: Dict[str, int] = {"duplicate_h2h_games": dedupe_h2h_games(conn),
                           "alternative_matches_flagged": mark_alternative(conn)}
    placeholder = ("sport_id = 3 AND result_flag IS NULL AND "
                   "((score1 = 0 AND score2 = 0) OR (score1 = 20 AND score2 = 0) OR (score1 = 0 AND score2 = 20))")
    ids = "SELECT id FROM h2h_games WHERE " + placeholder
    _run_sql(conn, f"DELETE FROM h2h_period_scores WHERE h2h_game_id IN ({ids})", {})
    out["placeholder_h2h_games"] = _run_sql(
        conn, "UPDATE h2h_games SET result_flag = CASE WHEN score1 = 0 AND score2 = 0 THEN 'no_score' "
              "ELSE 'forfeit' END, score1 = NULL, score2 = NULL, sub_score1 = NULL, sub_score2 = NULL, "
              f"winner = NULL WHERE {placeholder}", {}).rowcount or 0
    out["h2h_games_with_empty_periods"] = _run_sql(
        conn, "DELETE FROM h2h_period_scores WHERE h2h_game_id IN (SELECT g.id FROM h2h_games g "
              "JOIN h2h_period_scores p ON p.h2h_game_id = g.id WHERE g.sport_id = 3 AND "
              "((p.home_score = 0 AND p.away_score = 0) OR p.home_score IS NULL OR p.away_score IS NULL))",
        {}).rowcount or 0
    out["voided_results"] = _run_sql(
        conn, "UPDATE events SET final_score_home = NULL, final_score_away = NULL, winner = NULL, "
              f"result_status = {RESULT_STATUS_VOID} WHERE result_status = 3 AND sport_id = 3 AND "
              "((final_score_home = 0 AND final_score_away = 0) OR (final_score_home = 20 AND final_score_away = 0) "
              "OR (final_score_home = 0 AND final_score_away = 20))", {}).rowcount or 0
    conn.commit()
    out["aliases_added"] = resolve_team_aliases(conn)
    out["h2h_kind_changed"] = reclassify_h2h_kinds(conn)
    return out


def _h2h_key(g: Dict[str, Any]) -> tuple:
    """Identity of a stored H2H game row: the game and its result."""
    return (str(g.get("game_id")), _as_int(g.get("status")),
            _as_int(g.get("score1")), _as_int(g.get("score2")))


def _h2h_have(conn, event_ids: List[str]) -> Dict[str, set]:
    """``{event_id: {_h2h_key}}`` of H2H games already stored for the events."""
    out: Dict[str, set] = {}
    ids = [str(i) for i in event_ids]
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        if _is_orm(conn):
            from sqlalchemy import bindparam, text as _t
            stmt = _t("SELECT event_id, game_id, status, score1, score2 FROM h2h_games "
                      "WHERE event_id IN :ids").bindparams(bindparam("ids", expanding=True))
            rows = conn.execute(stmt, {"ids": chunk}).fetchall()
        else:
            rows = conn.execute(
                "SELECT event_id, game_id, status, score1, score2 FROM h2h_games WHERE event_id IN (%s)"
                % ",".join("?" * len(chunk)), chunk).fetchall()
        for r in rows:
            out.setdefault(r[0], set()).add((str(r[1]), r[2], r[3], r[4]))
    return out


def dedupe_h2h_games(conn) -> int:
    """Remove duplicate stored H2H games (same event, game and result), keeping the
    newest row, with their period scores. Idempotent; returns the games removed."""
    dup = ("SELECT id FROM h2h_games WHERE id NOT IN (SELECT MAX(id) FROM h2h_games "
           "GROUP BY event_id, game_id, status, score1, score2) "
           "OR id NOT IN (SELECT MAX(id) FROM h2h_games WHERE date_start IS NOT NULL "
           "GROUP BY event_id, date_start, team1_backend_id, team2_backend_id, score1, score2) "
           "AND date_start IS NOT NULL")
    # NULL-safe grouping: GROUP BY treats NULLs as one group, so NULL results dedupe too.
    if _is_orm(conn):
        from sqlalchemy import text as _t
        conn.execute(_t(f"DELETE FROM h2h_period_scores WHERE h2h_game_id IN ({dup})"))
        res = conn.execute(_t(f"DELETE FROM h2h_games WHERE id IN ({dup})"))
    else:
        conn.execute(f"DELETE FROM h2h_period_scores WHERE h2h_game_id IN ({dup})")
        res = conn.execute(f"DELETE FROM h2h_games WHERE id IN ({dup})")
    conn.commit()
    return max(res.rowcount or 0, 0)


def load_team_aliases(conn) -> Dict[str, str]:
    """``{alias_backend_id: canonical backend_id}`` — the second ids a team is seen under."""
    try:
        return {str(r[0]): str(r[1]) for r in _run_sql(
            conn, "SELECT alias_backend_id, backend_id FROM team_aliases", {}).fetchall()}
    except Exception:  # noqa: BLE001 — older store without the table
        return {}


def link_event_team_backend_ids(conn, event_id: str, h2h: Dict[str, Any]) -> None:
    """Give an event's two teams their ``backend_id`` from its H2H team list.

    A team stored from the feed (feed spelling) has no ``backend_id`` until its H2H
    arrives, and the H2H list may spell it differently, so a second team row gets
    the id. Match by name (see ``match_event_teams``); if the id already belongs to
    another row, point the event at that row instead of leaving the id unused."""
    row = _run_sql(conn, "SELECT home_name, away_name, home_team_id, away_team_id "
                         "FROM events WHERE event_id = :e", {"e": str(event_id)}).fetchone()
    if not row:
        return
    hb, ab = match_event_teams(h2h, row[0], row[1])
    for col, team_id, bid in (("home_team_id", row[2], hb), ("away_team_id", row[3], ab)):
        if not team_id or not bid:
            continue
        owner = _run_sql(conn, "SELECT team_id FROM teams WHERE backend_id = :b", {"b": bid}).fetchone()
        if owner is None:
            _run_sql(conn, "UPDATE teams SET backend_id = :b WHERE team_id = :t AND backend_id IS NULL",
                     {"b": bid, "t": team_id})
        elif owner[0] != team_id:
            _run_sql(conn, f"UPDATE events SET {col} = :t WHERE event_id = :e",
                     {"t": owner[0], "e": str(event_id)})


def _insert_h2h_games(conn, run_id: int, event_id: str, skin: str,
                      h2h: Dict[str, Any], at: str, *, sport_id: Optional[int] = None) -> None:
    """Insert an event's H2H games and their per-period scores (SQLite path).

    Games are deduplicated, classified (``kind``) and cleaned of placeholder scores
    first (see ``data_quality``). A game already stored for the event with the same
    result is not inserted again (a re-scrape used to double the history); a game
    whose result changed (a fixture that has since been played) is added as the
    newer row."""
    have = _h2h_have(conn, [event_id]).get(event_id, set())
    for g in prepare_h2h_games(h2h, sport_id=sport_id, aliases=load_team_aliases(conn)):
        if _h2h_key(g) in have:
            continue
        have.add(_h2h_key(g))
        h2h_game_id = int(conn.execute(
            "INSERT INTO h2h_games "
            "(run_id, event_id, skin, game_id, sport_id, team1_backend_id, "
            " team2_backend_id, date_start, score1, score2, sub_score1, "
            " sub_score2, winner, status, kind, result_flag, captured_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, event_id, skin, g.get("game_id"), _as_int(h2h.get("sport_id")),
             g.get("team1_id"), g.get("team2_id"), g.get("date_start"),
             _as_int(g.get("score1")), _as_int(g.get("score2")),
             _as_int(g.get("sub_score1")), _as_int(g.get("sub_score2")),
             _as_int(g.get("winner")), _as_int(g.get("status")),
             g.get("kind"), g.get("result_flag"), at),
        ).lastrowid)
        # Per-period breakdown, stored as the source reports it (no derived periods).
        for ps in g.get("periods") or []:
            conn.execute(
                "INSERT INTO h2h_period_scores "
                "(h2h_game_id, event_id, period_key, period_name, home_score, away_score) "
                "VALUES (?,?,?,?,?,?)",
                (h2h_game_id, event_id, _as_int(ps.get("period_key")),
                 ps.get("period_name"), _as_int(ps.get("home_score")),
                 _as_int(ps.get("away_score"))),
            )


def _last_coverage(conn, event_id: str) -> Dict[Any, str]:
    """Latest status per (dataset, subject, period) for an event."""
    sql = ("SELECT c.dataset, c.subject, c.period, c.status FROM coverage c "
           "JOIN (SELECT dataset, subject, period, MAX(id) mid FROM coverage "
           "WHERE event_id = {p} GROUP BY dataset, subject, period) m ON c.id = m.mid")
    if _is_orm(conn):
        from sqlalchemy import text as _t
        rows = conn.execute(_t(sql.format(p=":e")), {"e": event_id}).fetchall()
    else:
        rows = conn.execute(sql.format(p="?"), (event_id,)).fetchall()
    return {(r[0], r[1], r[2]): r[3] for r in rows}


def _as_int(v: Any) -> Optional[int]:
    try:
        return int(v) if v is not None and str(v) != "" else None
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Dimension get-or-create helpers (SELECT-then-INSERT — NULL-safe UPSERT)
# --------------------------------------------------------------------------- #
def _upsert_sport(conn, sport_id: Optional[int], name: Optional[str]) -> Optional[int]:
    if sport_id is None:
        return None
    conn.execute(
        "INSERT INTO sports (sport_id, name, slug) VALUES (?,?,?) "
        "ON CONFLICT(sport_id) DO UPDATE SET name=COALESCE(excluded.name, sports.name), "
        "slug=COALESCE(excluded.slug, sports.slug)",
        (sport_id, name, (name or "").lower() or None),
    )
    return sport_id


def _get_or_create_country(conn, name: Optional[str]) -> Optional[int]:
    if not name:
        return None
    row = conn.execute("SELECT country_id FROM countries WHERE name=?", (name,)).fetchone()
    if row:
        return row["country_id"]
    return int(conn.execute("INSERT INTO countries (name) VALUES (?)", (name,)).lastrowid)


def _upsert_league(conn, league_id, name, sport_id, country_id) -> Optional[int]:
    league_id = _as_int(league_id)
    if league_id is None:
        return None
    conn.execute(
        "INSERT INTO leagues (league_id, name, sport_id, country_id) VALUES (?,?,?,?) "
        "ON CONFLICT(league_id) DO UPDATE SET "
        "name=COALESCE(excluded.name, leagues.name), "
        "sport_id=COALESCE(excluded.sport_id, leagues.sport_id), "
        "country_id=COALESCE(excluded.country_id, leagues.country_id)",
        (league_id, name, sport_id, country_id),
    )
    return league_id


def _get_or_create_team(
    conn, name: Optional[str], sport_id: Optional[int],
    *, backend_id: Optional[str] = None, country_id: Optional[int] = None,
    feed_id: Optional[int] = None, image: Optional[str] = None,
    feed_country_id: Optional[int] = None,
) -> Optional[int]:
    def _backfill(team_id: int) -> int:
        # COALESCE-fill the GetGameZip attributes onto an existing row.
        conn.execute(
            "UPDATE teams SET feed_id=COALESCE(feed_id, ?), "
            "image=COALESCE(image, ?), feed_country_id=COALESCE(feed_country_id, ?) "
            "WHERE team_id=?",
            (feed_id, image, feed_country_id, team_id),
        )
        return team_id

    if backend_id:
        row = conn.execute("SELECT team_id FROM teams WHERE backend_id=?", (backend_id,)).fetchone()
        if row:
            if name:  # enrich name/country if we now know them
                # (name, sport) is unique: never rename onto another team's name.
                clash = conn.execute(
                    "SELECT 1 FROM teams WHERE name=? AND sport_id IS ? AND team_id<>?",
                    (name, sport_id, row["team_id"])).fetchone()
                conn.execute(
                    "UPDATE teams SET name=COALESCE(?, name), country_id=COALESCE(?, country_id) "
                    "WHERE team_id=?", (None if clash else name, country_id, row["team_id"]),
                )
            return _backfill(row["team_id"])
    if not name:
        return None
    row = conn.execute(
        "SELECT team_id, backend_id FROM teams WHERE name=? AND sport_id IS ?",
        (name, sport_id),
    ).fetchone()
    if row:
        if backend_id and not row["backend_id"]:  # backfill backend id/country
            conn.execute(
                "UPDATE teams SET backend_id=?, country_id=COALESCE(?, country_id) WHERE team_id=?",
                (backend_id, country_id, row["team_id"]),
            )
        return _backfill(row["team_id"])
    return int(conn.execute(
        "INSERT INTO teams (backend_id, name, sport_id, country_id, feed_id, image, feed_country_id) "
        "VALUES (?,?,?,?,?,?,?)",
        (backend_id, name, sport_id, country_id, feed_id, image, feed_country_id),
    ).lastrowid)


def _get_or_create_market(conn, name, market_type, raw_g) -> int:
    raw_g = _as_int(raw_g)
    row = conn.execute(
        "SELECT market_id FROM markets WHERE name IS ? AND market_type IS ? AND raw_g IS ?",
        (name, market_type, raw_g),
    ).fetchone()
    if row:
        return row["market_id"]
    return int(conn.execute(
        "INSERT INTO markets (name, market_type, raw_g) VALUES (?,?,?)",
        (name, market_type, raw_g),
    ).lastrowid)


# --------------------------------------------------------------------------- #
# "Last stored value" lookups — for change-only dedup (record movement, not
# heartbeats: a fast poll otherwise writes thousands of identical rows).
# --------------------------------------------------------------------------- #
def _sel_key(scope, market_id, selection_name, line, subject, period) -> str:
    """Stable, NOT-NULL identity for a selection — the dedup key for the odds
    3-state (+peak) collapse. Joined with a unit separator; None → empty so the
    unique index (event_id, skin, sel_key, state) never sees a NULL in sel_key."""
    return "\x1f".join(
        "" if p is None else str(p)
        for p in (scope, market_id, selection_name, line, subject, period))


def _event_started(start_time, at) -> bool:
    """True once the capture time ``at`` has reached kickoff ``start_time`` — one
    of the signals that closes a line (→ write the ``final`` state). Defensive:
    any unparseable/mismatched timestamp yields False (treat as not-yet-closed)."""
    try:
        s, a = _parse_ts(start_time), _parse_ts(at)
        return bool(s and a and a >= s)
    except (TypeError, ValueError):
        return False


def _last_odds(conn, event_id: str, skin: str) -> Dict[tuple, tuple]:
    """Latest (price, is_suspended) per (scope, market_id, selection, line) for a skin.

    Reads the ``current`` state row (or a legacy NULL-state tick, newest by
    snap_id) — never the open/peak/final rows, whose snap_id can be higher than
    the in-place-updated current row."""
    rows = conn.execute(
        "SELECT scope, market_id, selection_name, line, price, is_suspended, MAX(snap_id) "
        "FROM odds_snapshots WHERE event_id=? AND skin=? "
        "AND (state='current' OR state IS NULL) "
        "GROUP BY scope, market_id, selection_name, line",
        (event_id, skin),
    ).fetchall()
    return {(r["scope"], r["market_id"], r["selection_name"], r["line"]): (r["price"], r["is_suspended"])
            for r in rows}


def _odds_meta(conn, event_id: str, skin: str) -> Dict[str, dict]:
    """Per-selection retained-state facts for the write path, keyed by sel_key:
    ``{'open': bool, 'final': bool, 'peak': float|None}``. Lets persist decide,
    without a round-trip per selection, whether open/final are already written
    and whether a new price beats the stored peak."""
    meta: Dict[str, dict] = {}
    for r in conn.execute(
        "SELECT sel_key, state, price FROM odds_snapshots "
        "WHERE event_id=? AND skin=? AND sel_key IS NOT NULL "
        "AND state IN ('open','final','peak')",
        (event_id, skin),
    ).fetchall():
        m = meta.setdefault(r["sel_key"], {"open": False, "final": False, "peak": None})
        if r["state"] == "open":
            m["open"] = True
        elif r["state"] == "final":
            m["final"] = True
        elif r["state"] == "peak":
            m["peak"] = r["price"]
    return meta


def _last_state(conn, event_id: str, skin: str) -> Optional[tuple]:
    """The most recent observable state tuple for a skin (None if never seen)."""
    r = conn.execute(
        "SELECT status, is_live, score_home, score_away, minute, period, time_remaining "
        "FROM event_states WHERE event_id=? AND skin=? ORDER BY state_id DESC LIMIT 1",
        (event_id, skin),
    ).fetchone()
    return tuple(r) if r else None


def _last_periods(conn, event_id: str, skin: str) -> Dict[Any, tuple]:
    """Latest (period_name, home, away) per period_key for a skin."""
    rows = conn.execute(
        "SELECT period_key, period_name, home_score, away_score, MAX(id) "
        "FROM period_scores WHERE event_id=? AND skin=? GROUP BY period_key",
        (event_id, skin),
    ).fetchall()
    return {r["period_key"]: (r["period_name"], r["home_score"], r["away_score"]) for r in rows}


# --------------------------------------------------------------------------- #
# Persist
# --------------------------------------------------------------------------- #
# A newer id replaces an older one when it is the same game (teams + start + league). It must be as
# complete as the row it replaces: normally that means it has a venue when the older one has. A
# venue-less newer id still counts when it is a real listing, not a sub-game stub: not a known
# sub-game id, and it carries an H2H or a real market ladder (>= 8 markets) — the shape of the
# five B.League / NCAA re-listings that the plain venue rule left unlinked.
_NEWER_ID_OK = """e2.event_id > events.event_id
      AND (e2.venue IS NOT NULL OR events.venue IS NULL
           OR (e2.event_id NOT IN (SELECT sub_game_id FROM sub_games)
               AND (EXISTS (SELECT 1 FROM h2h_games h WHERE h.event_id = e2.event_id)
                    OR (SELECT COUNT(DISTINCT o.market_id) FROM odds_snapshots o
                        WHERE o.event_id = e2.event_id) >= 8)))"""
_SAME_GAME = """e2.home_name = events.home_name AND e2.away_name = events.away_name
      AND e2.start_time = events.start_time
      AND COALESCE(e2.league_id, -1) = COALESCE(events.league_id, -1)"""
_SUPERSEDE_SQL = f"""
UPDATE events SET superseded_by = (
    SELECT MAX(e2.event_id) FROM events e2
    WHERE {_SAME_GAME}
      AND {_NEWER_ID_OK})
WHERE superseded_by IS NULL AND EXISTS (
    SELECT 1 FROM events e2
    WHERE {_SAME_GAME}
      AND {_NEWER_ID_OK})
"""


def resolve_canonical(conn) -> int:
    """Give every event its ``canonical_event_id``: the id of the game's FINAL listing (itself when
    never replaced), following ``superseded_by`` to the end of a chain (A -> B -> C gives C), and
    point ``superseded_by`` straight at that final id (flattening chains). Rows are never moved
    or deleted, so first-seen times and every id's own odds/H2H stay as they were. Consumers group
    on ``canonical_event_id``. Idempotent; returns the number of rows changed."""
    rows = _run_sql(conn, "SELECT event_id, superseded_by, canonical_event_id FROM events", {}).fetchall()
    nxt = {r[0]: r[1] for r in rows}
    out = []
    for eid, sup, canon in rows:
        final, seen = eid, {eid}
        while nxt.get(final) and nxt[final] not in seen:     # cycle-safe
            final = nxt[final]
            seen.add(final)
        flat = final if sup else None
        if canon != final or (sup and sup != flat):
            out.append({"e": eid, "c": final, "s": flat})
    _run_many(conn, "UPDATE events SET canonical_event_id = :c, superseded_by = :s WHERE event_id = :e", out)
    conn.commit()
    return len(out)


def mark_superseded(conn) -> int:
    """Link RE-LISTED matches. The bookmaker re-lists a game under a new (higher)
    id; the old id then returns no data. Same teams + start time + league and an
    older id => ``superseded_by`` = the newest id. Non-destructive (rows are kept,
    only linked); idempotent. A replacement must be as complete as the row it
    replaces (a venue-less stub — e.g. a one-market sub-game with a higher id — never
    supersedes a real match). Returns the number of rows newly linked."""
    if _is_orm(conn):
        from sqlalchemy import text as _t
        n = conn.execute(_t(_SUPERSEDE_SQL)).rowcount
        conn.commit()
    else:
        n = conn.execute(_SUPERSEDE_SQL).rowcount
        conn.commit()
    resolve_canonical(conn)
    return int(n or 0)


def mark_alternative(conn) -> int:
    """Flag listings that are not real fixtures (``events.is_alternative``): the bookmaker's simulated
    "<League>. Alternative Matches" (real team names, no result is ever published) and the
    "1st teams (Points) / 2nd teams (Points)" novelty market. Derived from the league / team name;
    idempotent. Returns the number of rows newly flagged."""
    n = _run_sql(conn, "UPDATE events SET is_alternative = :t WHERE is_alternative = :f AND ("
                       "league_id IN (SELECT league_id FROM leagues WHERE LOWER(name) LIKE '%alternative matches%') "
                       "OR LOWER(COALESCE(home_name, '')) LIKE '% teams (points)' "
                       "OR LOWER(COALESCE(away_name, '')) LIKE '% teams (points)')",
                 {"t": True, "f": False}).rowcount
    conn.commit()
    return int(n or 0)


def persist_result(
    result: Dict[str, Any], path: PathLike | None = None, *,
    conn: Optional[Any] = None,
) -> int:
    """Persist one ``BetB2BScrapeResult.to_dict()`` payload; return the run_id.

    Dimensions (sports/countries/leagues/teams/events/markets) are UPSERT-ed to
    one row per entity; the fact tables are appended (time-series per run). Pass
    an open ``conn`` to reuse a connection; otherwise one is opened + closed.
    """
    owns = conn is None
    conn = conn or init_db(path)
    if _is_orm(conn):
        from . import store_fallback, store_orm
        try:
            run_id = store_orm.persist_result(conn, result)
            try:
                mark_superseded(conn)
                mark_alternative(conn)
            except Exception:  # noqa: BLE001 — linking is advisory; never fail a persist
                logger.exception("mark_superseded / mark_alternative failed")
        except Exception as exc:  # noqa: BLE001
            mirror = store_fallback.recover_write_failure("persist", exc, result, path)
            if mirror is not None:
                return mirror
            raise
        finally:
            if owns:
                conn.close()
        store_fallback.maybe_finish_drain()
        return run_id
    try:
        skin = result.get("skin") or ""
        at = result.get("extracted_at") or ""
        events: List[Dict[str, Any]] = result.get("events") or []
        sport_name = next((e.get("sport") for e in events if e.get("sport")), None)
        odds_ins = odds_skip = 0  # change-only dedup counters

        run_id = int(conn.execute(
            "INSERT INTO scrape_runs "
            "(skin, action, sport, url, extracted_at, duration_seconds, "
            " event_count, success, error, template_version) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (skin, result.get("action"), sport_name, result.get("url"), at,
             result.get("scrape_duration_seconds"), result.get("event_count", len(events)),
             1 if result.get("success") else 0, result.get("error"),
             result.get("template_version")),
        ).lastrowid)

        for ev in events:
            event_id = str(ev.get("event_id") or "").strip()
            if not event_id:
                continue

            # --- dimensions ---
            sport_id = _upsert_sport(conn, _as_int(ev.get("sport_id")), ev.get("sport"))
            country_id = _get_or_create_country(conn, ev.get("country"))
            league_id = _upsert_league(
                conn, ev.get("league_id"), ev.get("competition"), sport_id, country_id)
            home_bid, away_bid = (match_event_teams(ev["h2h_data"], ev.get("home"), ev.get("away"))
                                  if ev.get("h2h_data") else (None, None))
            home_id = _get_or_create_team(
                conn, ev.get("home"), sport_id, country_id=country_id, backend_id=home_bid,
                feed_id=_as_int(ev.get("home_team_feed_id")),
                image=ev.get("home_team_image"),
                feed_country_id=_as_int(ev.get("home_team_country_id")))
            away_id = _get_or_create_team(
                conn, ev.get("away"), sport_id, country_id=country_id, backend_id=away_bid,
                feed_id=_as_int(ev.get("away_team_feed_id")),
                image=ev.get("away_team_image"),
                feed_country_id=_as_int(ev.get("away_team_country_id")))

            conn.execute(
                "INSERT INTO events "
                "(event_id, sport_id, league_id, country_id, home_team_id, away_team_id, "
                " home_name, away_name, start_time, venue, stage, first_seen, last_seen, stat_game_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(event_id) DO UPDATE SET "
                "  sport_id=COALESCE(excluded.sport_id, events.sport_id), "
                "  league_id=COALESCE(excluded.league_id, events.league_id), "
                "  country_id=COALESCE(excluded.country_id, events.country_id), "
                "  home_team_id=COALESCE(excluded.home_team_id, events.home_team_id), "
                "  away_team_id=COALESCE(excluded.away_team_id, events.away_team_id), "
                "  start_time=COALESCE(excluded.start_time, events.start_time), "
                "  venue=COALESCE(excluded.venue, events.venue), "
                "  stage=COALESCE(excluded.stage, events.stage), "
                "  stat_game_id=COALESCE(events.stat_game_id, excluded.stat_game_id), "
                "  last_seen=excluded.last_seen",
                (event_id, sport_id, league_id, country_id, home_id, away_id,
                 ev.get("home"), ev.get("away"), ev.get("start_time"),
                 ev.get("venue"), ev.get("stage"), at, at, ev.get("stat_game_id")),
            )

            # --- facts: live state (only when it changed) ---
            state = (ev.get("status"), 1 if ev.get("is_live") else 0,
                     _as_int(ev.get("score_home")), _as_int(ev.get("score_away")),
                     _as_int(ev.get("minute")), ev.get("period"), ev.get("time_remaining"))
            if _last_state(conn, event_id, skin) != state:
                # WP rides along on the state row (not part of the change key —
                # it moves with odds, so it's captured whenever state changes).
                conn.execute(
                    "INSERT INTO event_states "
                    "(run_id, event_id, skin, status, is_live, score_home, score_away, "
                    " minute, period, time_remaining, wp_home, wp_away, captured_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (run_id, event_id, skin, *state,
                     ev.get("wp_home"), ev.get("wp_away"), at),
                )

            # --- facts: per-period scores (only changed periods) ---
            last_periods = _last_periods(conn, event_id, skin)
            for ps in ev.get("period_scores") or []:
                pk = _as_int(ps.get("period_key"))
                row = (ps.get("period_name"), _as_int(ps.get("home_score")), _as_int(ps.get("away_score")))
                if last_periods.get(pk) == row:
                    continue
                conn.execute(
                    "INSERT INTO period_scores "
                    "(run_id, event_id, skin, period_key, period_name, home_score, away_score, captured_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (run_id, event_id, skin, pk, *row, at),
                )
                last_periods[pk] = row

            # --- facts: odds — bounded states per selection (not a tick/run) ---
            # Keep one row each for the open / current / final / peak state of
            # every selection, deduped on (event_id, skin, sel_key, state),
            # instead of appending a row per price change. See engine handoff
            # 2026-12-24-odds-snapshots-3state.
            last_odds = _last_odds(conn, event_id, skin)
            odds_meta = _odds_meta(conn, event_id, skin)
            start_time = ev.get("start_time")
            # A re-listed match (superseded_by) is represented by its newer id: no new odds/H2H for it.
            superseded = conn.execute("SELECT superseded_by FROM events WHERE event_id=?",
                                      (event_id,)).fetchone()
            skip_facts = bool(superseded and superseded[0])
            seen_scopes: set = set()
            current_keys: set = set()
            _odds_cols = ("run_id, event_id, skin, market_id, selection_name, line, price, "
                          "is_suspended, raw_t, scope, captured_at, subject, period, state, sel_key")

            def _write_odds_states(market_id, name, line, scope, subject, period,
                                   price, susp, *, closed, raw_t):
                """Fold one selection's price into its open/current/final/peak rows."""
                nonlocal odds_ins, odds_skip
                sk = _sel_key(scope, market_id, name, line, subject, period)
                key = (scope, market_id, name, line)
                meta = odds_meta.setdefault(sk, {"open": False, "final": False, "peak": None})
                prev = last_odds.get(key)
                wrote = False

                def _put(state, p, sp, rt, *, overwrite):
                    tail = ("ON CONFLICT(event_id, skin, sel_key, state) DO UPDATE SET "
                            "price=excluded.price, is_suspended=excluded.is_suspended, "
                            "raw_t=excluded.raw_t, captured_at=excluded.captured_at, "
                            "run_id=excluded.run_id"
                            if overwrite else
                            "ON CONFLICT(event_id, skin, sel_key, state) DO NOTHING")
                    conn.execute(
                        f"INSERT INTO odds_snapshots ({_odds_cols}) "
                        f"VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) {tail}",
                        (run_id, event_id, skin, market_id, name, line, p, sp, rt,
                         scope, at, subject, period, state, sk))

                # open — first price ever seen; write once, never overwrite.
                if not meta["open"]:
                    _put("open", price, susp, raw_t, overwrite=False)
                    meta["open"] = True
                    wrote = True
                # peak — highest price ever seen (store-once / update-on-new-max);
                # protects the value rule (odds >= 2.00) against drift after open.
                if meta["peak"] is None or price > meta["peak"]:
                    _put("peak", price, susp, raw_t, overwrite=True)
                    meta["peak"] = price if meta["peak"] is None else max(meta["peak"], price)
                    wrote = True
                # final — closing/stop price; write once when the line closes. The
                # closing price is the last pre-close current (or this one if none).
                if closed and not meta["final"]:
                    fp = prev[0] if prev is not None else price
                    _put("final", fp, 1, None, overwrite=False)
                    meta["final"] = True
                    wrote = True
                # current — latest price; upsert on every change.
                if prev != (price, susp):
                    _put("current", price, susp, raw_t, overwrite=True)
                    last_odds[key] = (price, susp)
                    wrote = True

                odds_ins += 1 if wrote else 0
                odds_skip += 0 if wrote else 1

            for m in ([] if skip_facts else ev.get("markets") or []):
                market_id = _get_or_create_market(conn, m.get("name"), m.get("market_type"), m.get("raw_g"))
                scope = m.get("scope") or "FULL_MATCH"
                subject, period = classify(m.get("name"), scope)
                for s in m.get("selections") or []:
                    price = s.get("price")
                    if price is None:
                        continue
                    price = float(price)
                    susp = 1 if s.get("is_suspended") else 0
                    seen_scopes.add(scope)
                    current_keys.add((scope, market_id, s.get("name"), s.get("line")))
                    closed = bool(susp) or _event_started(start_time, at)
                    _write_odds_states(market_id, s.get("name"), s.get("line"), scope,
                                       subject, period, price, susp, closed=closed,
                                       raw_t=_as_int(s.get("raw_t")))
            for key, price in removed_selections(last_odds, seen_scopes, current_keys):
                # The line is gone from the source: it has closed. Record the final
                # (last) price and mark current suspended so it is not read as live.
                mname = conn.execute("SELECT name FROM markets WHERE market_id=?", (key[1],)).fetchone()
                subject, period = classify(mname[0] if mname else None, key[0])
                _write_odds_states(key[1], key[2], key[3], key[0], subject, period,
                                   price, 1, closed=True, raw_t=None)

            # --- facts: H2H (+ enrich teams dim from h2h team metadata) ---
            h2h = None if skip_facts else ev.get("h2h_data")
            if h2h:
                for t in h2h.get("teams") or []:
                    tc = t.get("country") or {}
                    _get_or_create_team(
                        conn, t.get("title"), _as_int(h2h.get("sport_id")) or sport_id,
                        backend_id=str(t.get("id")) if t.get("id") else None,
                        country_id=_get_or_create_country(conn, tc.get("title")),
                    )
                _insert_h2h_games(conn, run_id, event_id, skin, h2h, at)

            # --- facts: coverage (only when a status changed) ---
            last_cov = _last_coverage(conn, event_id)
            for c in ev.get("coverage") or []:
                ck = (c.get("dataset"), c.get("subject"), c.get("period"))
                if last_cov.get(ck) == c.get("status"):
                    continue
                conn.execute(
                    "INSERT INTO coverage (run_id, event_id, skin, dataset, subject, period, "
                    "status, captured_at) VALUES (?,?,?,?,?,?,?,?)",
                    (run_id, event_id, skin, c.get("dataset"), c.get("subject"),
                     c.get("period"), c.get("status"), at))

            # --- dimension: sub-games (SG[] — named per-period/per-stat groups) ---
            for sg in ev.get("sub_games") or []:
                sgid = str(sg.get("sub_game_id") or "").strip()
                if not sgid:
                    continue
                conn.execute(
                    "INSERT INTO sub_games "
                    "(sub_game_id, event_id, name, period, period_index, market_count, "
                    " sport_id, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(sub_game_id) DO UPDATE SET "
                    "  event_id=excluded.event_id, "
                    "  name=COALESCE(excluded.name, sub_games.name), "
                    "  period=COALESCE(excluded.period, sub_games.period), "
                    "  period_index=COALESCE(excluded.period_index, sub_games.period_index), "
                    "  market_count=COALESCE(excluded.market_count, sub_games.market_count), "
                    "  sport_id=COALESCE(excluded.sport_id, sub_games.sport_id), "
                    "  last_seen=excluded.last_seen",
                    (sgid, event_id, sg.get("name"), sg.get("period"),
                     _as_int(sg.get("period_index")), _as_int(sg.get("market_count")),
                     _as_int(sg.get("sport_id")), at, at),
                )

            # --- facts: statistics (flatten name/value dicts) ---
            for st in ev.get("statistics") or []:
                if isinstance(st, dict):
                    for k, v in st.items():
                        conn.execute(
                            "INSERT INTO statistics (run_id, event_id, skin, name, value, captured_at) "
                            "VALUES (?,?,?,?,?,?)",
                            (run_id, event_id, skin, str(k), str(v), at),
                        )
        conn.commit()
        try:
            mark_superseded(conn)
            mark_alternative(conn)
        except Exception:  # noqa: BLE001 — linking is advisory; never fail a persist
            logger.exception("mark_superseded / mark_alternative failed")
        logger.info(
            "persist run %d (skin=%s): %d odds changes stored, %d unchanged skipped",
            run_id, skin, odds_ins, odds_skip,
        )
        _fallback_after_write("persist", result)
        return run_id
    finally:
        if owns:
            conn.close()


# --------------------------------------------------------------------------- #
# Read helpers
# --------------------------------------------------------------------------- #
def latest_odds(conn, event_id: str, *, skin: Optional[str] = None):
    """Most recent price per (skin, market, selection) for one event."""
    if _is_orm(conn):
        from . import store_orm
        return store_orm.latest_odds(conn, event_id, skin=skin)
    sql = (
        "SELECT o.skin, m.name AS market_name, o.selection_name, o.line, o.price, "
        "       o.is_suspended, MAX(o.captured_at) AS captured_at "
        "FROM odds_snapshots o JOIN markets m ON m.market_id=o.market_id "
        "WHERE o.event_id=? AND (o.state='current' OR o.state IS NULL) "
        + ("AND o.skin=? " if skin else "")
        + "GROUP BY o.skin, m.name, o.selection_name, o.line "
        "ORDER BY o.skin, m.name, o.selection_name"
    )
    return conn.execute(sql, (event_id, skin) if skin else (event_id,)).fetchall()


def line_movement(conn, event_id, skin, market_name, selection_name) -> List[sqlite3.Row]:
    """The retained price points for one selection, oldest first.

    Under the 3-state (+peak) model this is the open / current / final / peak
    rows (plus any legacy NULL-state ticks), ordered by capture time — enough to
    read the open→current drift and the closing price, without the full tick
    history that used to accumulate here."""
    return conn.execute(
        "SELECT o.captured_at, o.price, o.is_suspended, o.state FROM odds_snapshots o "
        "JOIN markets m ON m.market_id=o.market_id "
        "WHERE o.event_id=? AND o.skin=? AND m.name=? AND o.selection_name=? "
        "ORDER BY o.captured_at, o.snap_id",
        (event_id, skin, market_name, selection_name),
    ).fetchall()


def cross_skin_odds(conn, event_id, market_name, selection_name) -> List[sqlite3.Row]:
    """Latest price for one selection across every skin — ascending, best last."""
    return conn.execute(
        "SELECT o.skin, o.price, o.line, MAX(o.captured_at) AS captured_at "
        "FROM odds_snapshots o JOIN markets m ON m.market_id=o.market_id "
        "WHERE o.event_id=? AND m.name=? AND o.selection_name=? "
        "AND (o.state='current' OR o.state IS NULL) "
        "GROUP BY o.skin ORDER BY o.price",
        (event_id, market_name, selection_name),
    ).fetchall()


def counts(conn) -> Dict[str, int]:
    """Row counts per table — a quick health/coverage summary."""
    if _is_orm(conn):
        from . import store_orm
        return store_orm.counts(conn)
    tables = [
        "sports", "countries", "leagues", "teams", "events", "markets", "sub_games",
        "scrape_runs", "event_states", "period_scores", "odds_snapshots",
        "h2h_games", "h2h_period_scores", "statistics", "coverage", "match_stats", "player_stats",
    ]
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


# --------------------------------------------------------------------------- #
# Control plane: scrape job queue (read/written by the remote-control API)
# --------------------------------------------------------------------------- #
def create_job(
    conn, *, skin: str, action: str, sport: Optional[str] = None,
    subgames: bool = False, count: Optional[int] = None,
    created_by: Optional[str] = None,
) -> int:
    """Insert a queued scrape job; return its job_id."""
    if _is_orm(conn):
        from . import store_orm
        return store_orm.create_job(conn, skin=skin, action=action, sport=sport,
                                    subgames=subgames, count=count, created_by=created_by)
    at = datetime.now(timezone.utc).isoformat()
    job_id = int(conn.execute(
        "INSERT INTO scraper_jobs "
        "(skin, sport, action, subgames, count, status, created_at, created_by) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (skin, sport, action, 1 if subgames else 0, count, "queued", at, created_by),
    ).lastrowid)
    conn.commit()
    return job_id


def claim_next_job(conn) -> Optional[sqlite3.Row]:
    """Atomically move the oldest queued job to 'running'; return it (or None).

    Single-flight: refuses if a job is already running (one Chromium at a time).
    """
    if _is_orm(conn):
        from . import store_orm
        return store_orm.claim_next_job(conn)
    if conn.execute("SELECT 1 FROM scraper_jobs WHERE status='running' LIMIT 1").fetchone():
        return None
    row = conn.execute(
        "SELECT * FROM scraper_jobs WHERE status='queued' ORDER BY job_id LIMIT 1"
    ).fetchone()
    if not row:
        return None
    conn.execute(
        "UPDATE scraper_jobs SET status='running', phase='starting', started_at=? "
        "WHERE job_id=? AND status='queued'",
        (datetime.now(timezone.utc).isoformat(), row["job_id"]),
    )
    conn.commit()
    return conn.execute("SELECT * FROM scraper_jobs WHERE job_id=?", (row["job_id"],)).fetchone()


def update_job_phase(conn, job_id: int, phase: str) -> None:
    """Set the live phase of a running job (progress signal for UIs). Cheap +
    best-effort — only affects rows still 'running'."""
    if _is_orm(conn):
        from . import store_orm
        return store_orm.update_job_phase(conn, job_id, phase)
    conn.execute(
        "UPDATE scraper_jobs SET phase=? WHERE job_id=? AND status='running'",
        (phase, job_id),
    )
    conn.commit()


def finish_job(
    conn, job_id: int, *, status: str, run_id: Optional[int] = None,
    event_count: Optional[int] = None, error: Optional[str] = None,
) -> None:
    """Mark a job terminal (succeeded/failed/cancelled) with its outcome.

    On success the phase is set to 'done'; on failure the last phase is kept so
    a UI can show *where* it broke (e.g. 'bootstrapping' → proxy/session issue).
    """
    if _is_orm(conn):
        from . import store_orm
        return store_orm.finish_job(conn, job_id, status=status, run_id=run_id,
                                    event_count=event_count, error=error)
    phase = "done" if status == "succeeded" else None  # None → leave phase as-is
    conn.execute(
        "UPDATE scraper_jobs SET status=?, finished_at=?, run_id=?, event_count=?, "
        "error=?, phase=COALESCE(?, phase) WHERE job_id=?",
        (status, datetime.now(timezone.utc).isoformat(), run_id, event_count,
         error, phase, job_id),
    )
    conn.commit()


def reset_orphan_jobs(conn) -> int:
    """On startup, fail any job stuck 'running' from a previous crash. Returns count."""
    if _is_orm(conn):
        from . import store_orm
        return store_orm.reset_orphan_jobs(conn)
    n = conn.execute("SELECT COUNT(*) FROM scraper_jobs WHERE status='running'").fetchone()[0]
    if n:
        conn.execute(
            "UPDATE scraper_jobs SET status='failed', finished_at=?, "
            "error='interrupted (service restart)' WHERE status='running'",
            (datetime.now(timezone.utc).isoformat(),),
        )
        conn.commit()
    return int(n)


def get_job(conn, job_id: int):
    if _is_orm(conn):
        from . import store_orm
        return store_orm.get_job(conn, job_id)
    return conn.execute("SELECT * FROM scraper_jobs WHERE job_id=?", (job_id,)).fetchone()


def events_last_seen(conn, event_ids, skin: Optional[str] = None) -> Dict[str, Any]:
    """``{event_id: last_seen}`` for the given ids (missing = never scraped).

    Used by the scheduler's skip filter (follow-up): a discovered event
    is fetched only if it's new (absent here) or its ``last_seen`` is older than
    the refresh window. ``last_seen`` is an ISO string (SQLite) or datetime (PG).
    With ``skin``, "last seen" is when THAT skin last stored the event
    (``event_states``, per run per skin); without it, when any skin did.
    """
    ids = [str(e) for e in event_ids]
    if not ids:
        return {}
    if _is_orm(conn):
        from . import store_orm
        return store_orm.events_last_seen(conn, ids, skin=skin)
    out: Dict[str, Any] = {}
    # chunk to stay well under SQLite's variable limit
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        if skin:
            q = ("SELECT event_id, MAX(captured_at) AS last_seen FROM event_states "
                 f"WHERE skin = ? AND event_id IN ({','.join('?' * len(chunk))}) "
                 "GROUP BY event_id")
            params = [skin, *chunk]
        else:
            q = f"SELECT event_id, last_seen FROM events WHERE event_id IN ({','.join('?' * len(chunk))})"
            params = chunk
        for r in conn.execute(q, params):
            out[r["event_id"]] = r["last_seen"]
    return out


def known_sub_game_ids(conn, ids) -> set:
    """Which of ``ids`` are already recorded as a sub-game of some stored event
    (``sub_games.sub_game_id``) — i.e. quarter/half/special groups, not matches."""
    ids = [str(i) for i in ids]
    out: set = set()
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        if _is_orm(conn):
            from sqlalchemy import bindparam, text as _t
            stmt = _t("SELECT sub_game_id FROM sub_games WHERE sub_game_id IN :ids").bindparams(
                bindparam("ids", expanding=True))
            out.update(r[0] for r in conn.execute(stmt, {"ids": chunk}))
        else:
            q = "SELECT sub_game_id FROM sub_games WHERE sub_game_id IN (%s)" % ",".join("?" * len(chunk))
            out.update(r[0] for r in conn.execute(q, chunk))
    return out


# Odds for a match starting soon go stale fast: re-fetch them hourly (see unprocessed_ids).
NEAR_START_HORIZON = 12 * 3600.0
NEAR_START_REFRESH = 3600.0


def unprocessed_ids(pairs, path: PathLike | None = None, *,
                    refresh_window: float = float('inf'),
                    skip_started: bool = True,
                    retry_incomplete_after: float = 3600.0,
                    near_horizon: float = NEAR_START_HORIZON,
                    near_refresh: float = NEAR_START_REFRESH,
                    skin: Optional[str] = None) -> List[str]:
    """Filter discovered ``[(event_id, start_epoch)]`` down to ids worth fetching:
    drop events already scraped within ``refresh_window`` seconds (default inf =
    never re-scrape a stored event; 0 = always re-fetch) and, if ``skip_started``, ones that have kicked off.
    A stored event whose coverage shows a failed or never-attempted totals fetch is kept
    once ``retry_incomplete_after`` seconds have passed since it was last seen.
    Works on whichever store ``init_db`` resolves (local SQLite or remote DB), so
    several machines sharing one remote store skip each other's work.
    With ``skin``, "already scraped" means by THAT skin — brands price their own
    odds, so a match another skin stored is still fetched for this one; without
    it, a match any skin stored is skipped.

    A stored match that starts within ``near_horizon`` seconds is the one a bettor
    (and the engine) will act on, so its odds are re-fetched once they are
    ``near_refresh`` seconds old whatever ``refresh_window`` says: an old totals
    line is a different bet from the bookmaker's current one."""
    import time
    ids = [i for i, _ in pairs]
    last_seen: Dict[str, Any] = {}
    sub_ids: set = set()
    incomplete: set = set()
    # Read the SHARED remote store (when configured) as well as the local one, so a
    # second machine skips what the first already scraped — even in `mirror` mode,
    # where init_db() hands back only the local copy. Remote unreachable -> local only.
    sources = []
    if os.environ.get("DATABASE_URL") and store_mode() != "local":
        try:
            from . import store_orm
            sources.append(store_orm.connect())
        except Exception as exc:  # noqa: BLE001
            logger.warning("skip filter: remote store unreachable (%s) — using the local copy", exc)
    sources.append(init_db(path) if store_mode() != "remote" or not sources else None)
    for conn in [c for c in sources if c is not None]:
        try:
            for eid, seen in events_last_seen(conn, ids, skin=skin).items():
                if eid not in last_seen or (seen is not None and str(seen) > str(last_seen[eid])):
                    last_seen[eid] = seen
            sub_ids |= known_sub_game_ids(conn, ids)
            incomplete |= incomplete_event_ids(conn, ids, skin=skin)
        except Exception as exc:  # noqa: BLE001
            logger.warning("skip filter: read failed on one store (%s)", exc)
        finally:
            conn.close()
    now = time.time()
    keep: List[str] = []
    for eid, start in pairs:
        if eid in sub_ids:        # a quarter/half/special group, not a match
            continue
        try:
            if skip_started and start is not None and float(start) <= now:
                continue
        except (TypeError, ValueError):
            pass
        seen = last_seen.get(eid)
        if seen is None:
            keep.append(eid)
            continue
        from datetime import datetime, timezone
        try:
            dt = seen if isinstance(seen, datetime) else datetime.fromisoformat(str(seen))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age = now - dt.timestamp()
        except ValueError:
            age = float("inf")
        window = refresh_window
        try:
            if start is not None and 0 < float(start) - now <= near_horizon:
                window = min(window, near_refresh)
        except (TypeError, ValueError):
            pass
        if age >= window:
            keep.append(eid)
        elif eid in incomplete and age >= retry_incomplete_after:
            keep.append(eid)      # stored, but part of its market data failed or was never fetched
    return keep


def incomplete_event_ids(conn, event_ids, skin: Optional[str] = None) -> set:
    """Events whose latest totals coverage says a fetch failed or was never attempted
    (``fetch_failed`` / ``not_attempted``). Events with no coverage rows are not
    counted: nothing says they are incomplete. With ``skin``, only that skin's
    coverage rows count — another skin's failed fetch is not this skin's problem."""
    ids = [str(i) for i in event_ids]
    out: set = set()
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        sql = ("SELECT DISTINCT c.event_id FROM coverage c JOIN (SELECT event_id, subject, period, "
               "MAX(id) mid FROM coverage WHERE dataset = 'totals'{skin} AND event_id IN {ph} "
               "GROUP BY event_id, subject, period) m ON c.id = m.mid "
               "WHERE c.status IN ('fetch_failed', 'not_attempted')")
        params = ({"skin": skin} if skin else {})
        if _is_orm(conn):
            from sqlalchemy import bindparam, text as _t
            rows = conn.execute(_t(sql.format(ph=":ids", skin=" AND skin = :skin" if skin else "")).bindparams(
                bindparam("ids", expanding=True)), {"ids": chunk, **params}).fetchall()
        else:
            rows = conn.execute(sql.format(ph="(%s)" % ",".join("?" * len(chunk)),
                                           skin=" AND skin = ?" if skin else ""),
                                ([skin] if skin else []) + chunk).fetchall()
        out.update(r[0] for r in rows)
    return out


def probe_state(ids, path: PathLike | None = None, dataset: str = "h2h", *,
                retry_none_hours: float = 24.0) -> tuple:
    """What the store already knows about a probe, so it is not repeated:
    ``(have, recent_none)`` — event ids that already HAVE the data (``h2h``: stored games;
    ``stat_id``: a stored stat id), and ids the source recently answered "no data" for
    (latest ``dataset`` coverage row is ``not_offered`` and newer than ``retry_none_hours``).
    Reads the shared remote store as well as the local one, like :func:`unprocessed_ids`;
    anything unreadable simply means "unknown" (the probe goes ahead)."""
    ids = [str(i) for i in ids]
    have: set = set()
    none: set = set()
    sources = []
    if os.environ.get("DATABASE_URL") and store_mode() != "local":
        try:
            from . import store_orm
            sources.append(store_orm.connect())
        except Exception:  # noqa: BLE001
            pass
    try:
        sources.append(init_db(path) if store_mode() != "remote" or not sources else None)
    except Exception:  # noqa: BLE001
        pass
    now = datetime.now(timezone.utc)
    for conn in [c for c in sources if c is not None]:
        try:
            for i in range(0, len(ids), 400):
                chunk = ids[i:i + 400]
                ph = ",".join(f":p{n}" for n in range(len(chunk)))
                params = {f"p{n}": v for n, v in enumerate(chunk)}
                if dataset == "h2h":
                    q = f"SELECT DISTINCT event_id FROM h2h_games WHERE event_id IN ({ph})"
                else:
                    q = f"SELECT event_id FROM events WHERE stat_game_id IS NOT NULL AND event_id IN ({ph})"
                have |= {r[0] for r in _run_sql(conn, q, params).fetchall()}
                q = (f"SELECT c.event_id, c.status, c.captured_at FROM coverage c JOIN (SELECT event_id, "
                     f"MAX(id) mid FROM coverage WHERE dataset = '{dataset}' AND event_id IN ({ph}) "
                     f"GROUP BY event_id) m ON c.id = m.mid")
                for eid, status, at in _run_sql(conn, q, params).fetchall():
                    when = _parse_ts(at)
                    if status == "not_offered" and when and (now - when).total_seconds() < retry_none_hours * 3600:
                        none.add(eid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("probe state (%s): read failed on one store (%s)", dataset, exc)
        finally:
            conn.close()
    return have, none - have


def events_missing_stat_id(conn, *, limit: int = 150, retry_none_hours: float = 24.0) -> List[str]:
    """Event ids of real matches (two teams) with no statisticfeed id yet — the
    backfill queue for events stored before stat ids were captured. Newest first,
    since ``v1/Game?id=<event id>`` only resolves for recent/upcoming games. An event the
    source answered "no data" for is left alone for ``retry_none_hours``."""
    sql = ("SELECT event_id FROM events WHERE stat_game_id IS NULL "
           "AND away_name IS NOT NULL AND away_name <> '' AND superseded_by IS NULL "
           "ORDER BY start_time DESC")
    cov = ("SELECT c.event_id, c.status, c.captured_at FROM coverage c JOIN (SELECT event_id, "
           "MAX(id) mid FROM coverage WHERE dataset = 'stat_id' GROUP BY event_id) m ON c.id = m.mid")
    rows = [r[0] for r in _run_sql(conn, sql, {}).fetchall()]
    now = datetime.now(timezone.utc)
    recent = set()
    for eid, status, at in _run_sql(conn, cov, {}).fetchall():
        when = _parse_ts(at)
        if status == "not_offered" and when and (now - when).total_seconds() < retry_none_hours * 3600:
            recent.add(eid)
    return [e for e in rows if e not in recent][:int(limit)]


def relabel_h2h_periods(conn) -> int:
    """Rewrite stored basketball H2H period names to the fixed vocabulary
    (quarters, and key 4 = overtime). Idempotent; returns the rows changed."""
    from .labels import _H2H_BASKETBALL
    changed = 0
    for key, label in _H2H_BASKETBALL.items():
        base = ("UPDATE h2h_period_scores SET period_name = {l1} WHERE period_key = {k} "
                "AND (period_name IS NULL OR period_name <> {l2}) AND h2h_game_id IN "
                "(SELECT id FROM h2h_games WHERE sport_id = 3)")
        if _is_orm(conn):
            from sqlalchemy import text as _t
            res = conn.execute(_t(base.format(l1=":l", l2=":l", k=":k")), {"l": label, "k": key})
        else:
            res = conn.execute(base.format(l1="?", l2="?", k="?"), (label, key, label))
        changed += max(res.rowcount or 0, 0)
    conn.commit()
    return changed


def _parse_ts(v: Any) -> Optional[datetime]:
    """An ISO string (SQLite) or datetime (Postgres) → aware UTC datetime."""
    if v is None or v == "":
        return None
    if isinstance(v, str):
        try:
            v = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def events_missing_h2h(conn, *, limit: int = 300, retry_none_hours: float = 24.0) -> List[str]:
    """Event ids of upcoming real matches with no H2H stored — the H2H backfill
    queue. H2H is requested when a match is first stored and a failed attempt
    was never retried; this is the retry. An event the source answered "no H2H"
    for is left alone for ``retry_none_hours`` before it is asked again."""
    sql = ("SELECT e.event_id, e.start_time, "
           "EXISTS (SELECT 1 FROM h2h_games h WHERE h.event_id = e.event_id) FROM events e "
           "WHERE e.superseded_by IS NULL AND e.away_name IS NOT NULL AND e.away_name <> '' "
           "AND (NOT EXISTS (SELECT 1 FROM h2h_games h WHERE h.event_id = e.event_id) "
           "     OR EXISTS (SELECT 1 FROM teams t WHERE t.backend_id IS NULL "
           "                AND t.team_id IN (e.home_team_id, e.away_team_id))) "
           "ORDER BY e.start_time")
    cov_sql = ("SELECT c.event_id, c.status, c.captured_at FROM coverage c JOIN "
               "(SELECT event_id, MAX(id) mid FROM coverage WHERE dataset = 'h2h' "
               "GROUP BY event_id) m ON c.id = m.mid")
    if _is_orm(conn):
        from sqlalchemy import text as _t
        rows = conn.execute(_t(sql)).fetchall()
        cov = conn.execute(_t(cov_sql)).fetchall()
    else:
        rows = conn.execute(sql).fetchall()
        cov = conn.execute(cov_sql).fetchall()
    now = datetime.now(timezone.utc)
    recent_none, recent_any = set(), set()
    for eid, status, at in cov:
        when = _parse_ts(at)
        if when and (now - when).total_seconds() < retry_none_hours * 3600:
            recent_any.add(eid)
            if status == "not_offered":
                recent_none.add(eid)
    out: List[str] = []
    for eid, start, has_h2h in rows:
        st = _parse_ts(start)
        # An event that already has H2H is only asked again to learn its teams' backend ids,
        # and not more than once per window (the answer may simply not name them).
        skip = recent_any if has_h2h else recent_none
        if (st is None or st > now) and eid not in skip:
            out.append(eid)
    return out[:limit]


def begin_backfill_run(conn, skin: str, action: str, *, at: Optional[str] = None) -> int:
    """A ``scrape_runs`` row to hang backfilled facts on; returns its run_id."""
    at = at or datetime.now(timezone.utc).isoformat()
    if _is_orm(conn):
        from . import store_orm
        return store_orm.begin_backfill_run(conn, skin, action, at)
    run_id = int(conn.execute(
        "INSERT INTO scrape_runs (skin, action, sport, url, extracted_at, event_count, success) "
        "VALUES (?,?,?,?,?,?,?)", (skin, action, None, None, at, 0, 1)).lastrowid)
    conn.commit()
    return run_id


def record_h2h(conn, run_id: int, event_id: str, skin: str, h2h: Optional[Dict[str, Any]],
               status: str, *, at: Optional[str] = None) -> None:
    """Store an H2H payload fetched after the event was first stored, and log the
    attempt in ``coverage`` (always — it is the retry throttle). ``status`` is the
    coverage status (offered | not_offered | fetch_failed); ``h2h`` the
    ``H2HData.to_dict()`` payload, or None when there is none."""
    at = at or datetime.now(timezone.utc).isoformat()
    if _is_orm(conn):
        from . import store_orm
        return store_orm.record_h2h(conn, run_id, event_id, skin, h2h, status, at)
    if h2h:
        sport_id = _as_int(h2h.get("sport_id"))
        for t in h2h.get("teams") or []:
            tc = t.get("country") or {}
            _get_or_create_team(
                conn, t.get("title"), sport_id,
                backend_id=str(t.get("id")) if t.get("id") else None,
                country_id=_get_or_create_country(conn, tc.get("title")))
        link_event_team_backend_ids(conn, event_id, h2h)
        _insert_h2h_games(conn, run_id, event_id, skin, h2h, at, sport_id=sport_id)
    conn.execute(
        "INSERT INTO coverage (run_id, event_id, skin, dataset, subject, period, status, captured_at) "
        "VALUES (?,?,?,?,?,?,?,?)", (run_id, event_id, skin, "h2h", None, None, status, at))
    conn.commit()


# Results re-ask backoff: a finished match the source has not scored yet answers
# "no data" (204) on every probe. Without a throttle the results pass re-asks the
# whole unresolved backlog every run (~30 min) until the 7-day give-up — hundreds
# of 204s per run for a handful of fills, against the "be gentle with the
# endpoints" rule. The backoff is scaled by how long ago the match started so the
# tier that matters for grading is never slowed: fresh matches keep full cadence;
# only the stale tail that the source has no data for yet is asked less often.
RESULT_FRESH_WINDOW_H = 24.0   # younger than this: ask every run, never throttle
RESULT_RETRY_RECENT_H = 1.0    # 1-3 days old: re-ask at most hourly
RESULT_RETRY_OLD_H = 6.0       # older than 3 days: re-ask every few hours


def _result_backoff_skip(start_dt, cov_status, cov_when, now) -> bool:
    """True if a still-unresolved match should be skipped THIS run: it is past the
    fresh window and was probed within its tier's window with the source still
    answering "no result yet" (``not_offered``). Matches younger than
    ``RESULT_FRESH_WINDOW_H``, and matches with no recent ``not_offered`` probe,
    are never skipped — so a match never gets scored later than it would have."""
    if start_dt is None:
        return False
    age_h = (now - start_dt).total_seconds() / 3600.0
    if age_h < RESULT_FRESH_WINDOW_H:
        return False
    if cov_status != "not_offered" or cov_when is None:
        return False
    window_h = RESULT_RETRY_RECENT_H if age_h < 72.0 else RESULT_RETRY_OLD_H
    return (now - cov_when).total_seconds() < window_h * 3600.0


def _latest_result_coverage(conn, event_ids) -> Dict[str, tuple]:
    """``{event_id: (status, captured_at)}`` — the latest ``result`` coverage row
    per event, for the re-ask backoff. Portable across both backends."""
    out: Dict[str, tuple] = {}
    ids = [str(e) for e in event_ids]
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        ph = ",".join(f":p{n}" for n in range(len(chunk)))
        params = {f"p{n}": v for n, v in enumerate(chunk)}
        rows = _run_sql(conn,
            f"SELECT c.event_id, c.status, c.captured_at FROM coverage c "
            f"JOIN (SELECT event_id, MAX(id) mid FROM coverage "
            f"WHERE dataset = 'result' AND event_id IN ({ph}) GROUP BY event_id) m "
            f"ON c.id = m.mid", params).fetchall()
        for eid, status, at in rows:
            out[eid] = (status, _parse_ts(at))
    return out


def events_needing_results(conn, *, min_age_seconds: float = 9000.0, limit: int = 200):
    """(event_id, stat_game_id) for real matches past ``min_age`` (default 2.5h)
    with no result yet — the results pass's work list, oldest first. Simulated
    "Alternative Matches" leagues are left out (the source never resolves them).
    A match the source has already answered "no result yet" for gets an age-scaled
    re-ask backoff (:func:`_result_backoff_skip`) so the stale tail is not re-probed
    every run; fresh matches are never throttled."""
    now = datetime.now(timezone.utc)
    cutoff = _ts_for(conn, (now - timedelta(seconds=min_age_seconds)).isoformat())
    cands = _run_sql(conn,
        "SELECT event_id, stat_game_id, start_time FROM events "
        "WHERE away_team_id IS NOT NULL AND start_time IS NOT NULL AND start_time < :c "
        "AND result_status IS NULL AND COALESCE(is_alternative, FALSE) = FALSE "
        "ORDER BY start_time", {"c": cutoff}).fetchall()
    if not cands:
        return []
    last = _latest_result_coverage(conn, [r[0] for r in cands])
    out = []
    for eid, sid, st in cands:
        cov_status, cov_when = last.get(eid) or (None, None)
        if _result_backoff_skip(_parse_ts(st), cov_status, cov_when, now):
            continue
        out.append((eid, sid))
        if len(out) >= limit:
            break
    return out


def _live_period_is_final(period) -> bool:
    """True when a live snapshot's period label marks the game as OVER — the live board
    shows "Game finished" (seen across betb2b skins) for an ended match, so that snapshot's
    score is the true final. Matched loosely to also catch "finished" / "ended" / "full time"."""
    if not period or not isinstance(period, str):
        return False
    p = period.lower()
    return "finish" in p or "ended" in p or "full time" in p or "full-time" in p


def promote_live_results(conn, skin: str, *, currently_live_ids=frozenset(),
                         min_age_seconds: float = 9000.0, at: Optional[str] = None) -> int:
    """Promote the last-seen LIVE score to a final result for finished matches the
    retained results feed will never resolve, and return how many were promoted.

    The results pass reads final scores only from statisticfeed ``v1/Game``, which
    covers major leagues but answers "no data" for minor ones (France National 1,
    China D-League, the G-League, …). Their scores are only ever on the live board,
    so once the game ends they are lost unless captured live. This bridges that gap.

    A match qualifies when ALL hold: past ``min_age``, still ``result_status IS NULL``,
    not an Alternative listing, statisticfeed has already answered "no result" for it
    (a ``result``/``not_offered`` coverage row — so we never pre-empt the authoritative
    feed, which stays the source for leagues it covers), and we captured at least one live
    ``event_states`` row carrying a score. Finished is read two ways: the live board labels
    an ended game's period "Game finished" (see :func:`_live_period_is_final`) — the score
    then is the true final, promoted even while the game lingers on the board; otherwise the
    game is taken as finished once it has dropped off the board (``currently_live_ids``). The
    latest live score becomes the final result (``result_status = 3`` via :func:`record_result`,
    so the placeholder / forfeit guard still applies) with a ``result_live`` coverage row marking
    provenance. The live score is read across skins — a game's score is universal (unlike odds)."""
    now = datetime.now(timezone.utc)
    cutoff = _ts_for(conn, (now - timedelta(seconds=min_age_seconds)).isoformat())
    live = {str(i) for i in currently_live_ids}
    cands = _run_sql(conn,
        "SELECT e.event_id FROM events e "
        "WHERE e.start_time IS NOT NULL AND e.start_time < :c "
        "AND e.result_status IS NULL AND COALESCE(e.is_alternative, FALSE) = FALSE "
        "AND EXISTS (SELECT 1 FROM coverage cv WHERE cv.event_id = e.event_id "
        "            AND cv.dataset = 'result' AND cv.status = 'not_offered') "
        "ORDER BY e.start_time", {"c": cutoff}).fetchall()
    at = at or now.isoformat()
    promoted = 0
    rid = None
    for (eid,) in cands:
        row = _run_sql(conn,
            "SELECT score_home, score_away, period FROM event_states "
            "WHERE event_id = :e AND COALESCE(is_live, FALSE) = TRUE "
            "AND score_home IS NOT NULL AND score_away IS NOT NULL "
            "ORDER BY state_id DESC LIMIT 1", {"e": str(eid)}).fetchone()
        if not row:
            continue
        # Still playing — on the board and not yet labelled finished: wait for the final.
        if str(eid) in live and not _live_period_is_final(row[2]):
            continue
        sh, sa = _as_int(row[0]), _as_int(row[1])
        if sh is None or sa is None:
            continue
        winner = 1 if sh > sa else (2 if sa > sh else 0)
        record_result(conn, eid, score_home=sh, score_away=sa, winner=winner, status=3, at=at)
        if rid is None:
            rid = begin_backfill_run(conn, skin, "results_live", at=at)
        record_coverage(conn, rid, eid, skin, "result", "result_live", at=at)
        promoted += 1
    return promoted


def events_by_ids(conn, event_ids):
    """(event_id, stat_game_id, result_status) for the given stored events — the work list of an
    on-demand ``results --event`` run. Ids the store does not know are simply absent."""
    out = []
    for eid in event_ids:
        row = _run_sql(conn, "SELECT event_id, stat_game_id, result_status FROM events "
                             "WHERE event_id = :e", {"e": str(eid)}).fetchone()
        if row:
            out.append((row[0], row[1], row[2]))
    return out


def _ts_for(conn, at):
    """A timestamp in the form the backend wants: datetime for Postgres, ISO text for SQLite."""
    if _is_orm(conn):
        return _parse_ts(at) or datetime.now(timezone.utc)
    return at or datetime.now(timezone.utc).isoformat()


def _run_sql(conn, sql: str, params: Dict[str, Any]):
    """Run a named-parameter statement (``:name``) on either backend."""
    if _is_orm(conn):
        from sqlalchemy import text as _t
        return conn.execute(_t(sql), params)
    import re
    names = re.findall(r":([a-z_0-9]+)", sql)
    return conn.execute(re.sub(r":[a-z_0-9]+", "?", sql), [params[n] for n in names])


def record_coverage(conn, run_id: int, event_id: str, skin: str, dataset: str,
                    status: str, *, at: Optional[str] = None) -> None:
    """Log one coverage row (always) for a dataset with no subject/period, e.g. ``result``."""
    _run_sql(conn, "INSERT INTO coverage (run_id, event_id, skin, dataset, subject, period, status, captured_at) "
                   "VALUES (:r, :e, :s, :d, NULL, NULL, :st, :at)",
             {"r": run_id, "e": event_id, "s": skin, "d": dataset, "st": status, "at": _ts_for(conn, at)})
    conn.commit()


def record_results_no_data(conn, run_id: int, event_ids, skin: str, *, at: Optional[str] = None) -> int:
    """Throttle marker for the results re-ask backoff: the source still had no
    result for these finished matches this run. One ``result``/``not_offered``
    coverage row each (``events_needing_results`` reads the latest to decide when
    to ask again). The 7-day ``give_up_results`` writes the same row but also sets
    ``result_status = -1``; these do not — the match is still open, just not re-probed
    for a while. Returns rows written."""
    when = _ts_for(conn, at)
    rows = [{"r": run_id, "e": str(e), "s": skin, "st": "not_offered", "at": when}
            for e in event_ids]
    if not rows:
        return 0
    _run_many(conn, "INSERT INTO coverage (run_id, event_id, skin, dataset, subject, period, status, captured_at) "
                    "VALUES (:r, :e, :s, 'result', NULL, NULL, :st, :at)", rows)
    conn.commit()
    return len(rows)


def record_period_results(conn, run_id: int, event_id: str, skin: str,
                          periods: List[Dict[str, Any]], *, at: Optional[str] = None) -> int:
    """Store a finished match's per-period scores from the results lookup, as the source
    reports them (the ``type 0`` "Result" row is the final total, not a period, and is
    left to the event's final score). A period already stored with the same score (from
    a live scrape) is not stored again. Returns the rows added."""
    from .labels import h2h_period_label
    sport = _run_sql(conn, "SELECT sport_id FROM events WHERE event_id = :e", {"e": event_id}).fetchone()
    sport_id = sport[0] if sport else None
    have = {(r[0], r[1], r[2]) for r in _run_sql(
        conn, "SELECT period_key, home_score, away_score FROM period_scores WHERE event_id = :e",
        {"e": event_id}).fetchall()}
    added = 0
    rows: List[Dict[str, Any]] = []
    when = _ts_for(conn, at)
    for p in periods or []:
        key = _as_int(p.get("type"))
        if not key:                       # 0 / missing: the final total, not a period
            continue
        home, away = _as_int(p.get("score1")), _as_int(p.get("score2"))
        if (key, home, away) in have:
            continue
        name = h2h_period_label(key, sport_id, str(p.get("title") or ""))
        rows.append({"r": run_id, "e": event_id, "s": skin, "k": key, "n": name, "h": home,
                     "a": away, "at": when})
        have.add((key, home, away))
        added += 1
    _run_many(conn, "INSERT INTO period_scores (run_id, event_id, skin, period_key, period_name, "
                    "home_score, away_score, captured_at) VALUES (:r, :e, :s, :k, :n, :h, :a, :at)", rows)
    conn.commit()
    return added


def events_missing_period_scores(conn, *, limit: int = 200) -> List[tuple]:
    """``(event_id, stat_game_id)`` of finished matches (final score recorded) that have no
    per-period scores and were not already checked: the queue for backfilling quarter
    scores onto matches resolved before the results pass stored them. A match the source
    gave no periods for gets a ``result_periods`` coverage row and leaves the queue."""
    rows = _run_sql(conn,
        "SELECT e.event_id, e.stat_game_id FROM events e WHERE e.result_status = 3 "
        "AND NOT EXISTS (SELECT 1 FROM period_scores p WHERE p.event_id = e.event_id) "
        "AND NOT EXISTS (SELECT 1 FROM coverage c WHERE c.event_id = e.event_id "
        "AND c.dataset = 'result_periods') ORDER BY e.start_time", {}).fetchall()
    return [(r[0], r[1]) for r in rows][:limit]


def _run_many(conn, sql: str, rows: List[Dict[str, Any]]) -> None:
    """Insert many rows with one statement (named ``:params``) on either backend."""
    if not rows:
        return
    if _is_orm(conn):
        from sqlalchemy import text as _t
        conn.execute(_t(sql), rows)
        return
    import re
    names = re.findall(r":([a-z_0-9]+)", sql)
    conn.executemany(re.sub(r":[a-z_0-9]+", "?", sql), [[r[n] for n in names] for r in rows])


def _num(v: Any) -> Optional[float]:
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def events_missing_match_stats(conn, *, limit: int = 100, retry_none_hours: float = 24.0,
                               max_age_days: float = 7.0) -> List[tuple]:
    """``(event_id, stat_game_id)`` of finished matches (final score recorded, started within
    ``max_age_days``) with no team statistics stored yet — the post-match statistics queue. A
    match the source had no statistics for waits ``retry_none_hours`` before it is asked again; one
    it gave only player (or only team) statistics for is complete and not asked again."""
    rows = _run_sql(conn,
        "SELECT e.event_id, e.stat_game_id, e.start_time FROM events e WHERE e.result_status = 3 "
        "AND NOT EXISTS (SELECT 1 FROM match_stats m WHERE m.event_id = e.event_id) "
        "AND NOT EXISTS (SELECT 1 FROM player_stats p WHERE p.event_id = e.event_id) "
        "ORDER BY e.start_time DESC", {}).fetchall()
    cov = _run_sql(conn,
        "SELECT c.event_id, c.status, c.captured_at FROM coverage c JOIN (SELECT event_id, MAX(id) mid "
        "FROM coverage WHERE dataset = 'match_stats' GROUP BY event_id) x ON c.id = x.mid", {}).fetchall()
    now = datetime.now(timezone.utc)
    # "offered" means statistics were stored (team and/or player rows): never ask again, even
    # when the source gave only one of the two. "not_offered" waits out the retry window.
    recent = {eid for eid, st, at in cov if st == "offered" or (st == "not_offered" and _parse_ts(at)
              and (now - _parse_ts(at)).total_seconds() < retry_none_hours * 3600)}
    out = []
    for eid, sid, start in rows:
        st = _parse_ts(start)
        if eid in recent or (st and (now - st).total_seconds() > max_age_days * 86400):
            continue
        out.append((eid, sid))
    return out[:limit]


def record_match_stats(conn, run_id: int, event_id: str, skin: str,
                       parsed: Dict[str, List[Dict[str, Any]]], *, at: Optional[str] = None) -> tuple:
    """Store a played match's team and player statistics exactly as the source reports them.
    Returns ``(team_rows, player_rows)`` added."""
    when = _ts_for(conn, at)
    orm = _is_orm(conn)
    team = [{"r": run_id, "e": event_id, "s": skin, "p": t.get("period"), "pk": t.get("period_key"),
             "g": t.get("group_title"), "st": t.get("stat_type"), "t": t.get("stat_title"),
             "h": _num(t.get("home_value")), "a": _num(t.get("away_value")),
             "pc": bool(t.get("is_percent")) if orm else (1 if t.get("is_percent") else 0), "at": when}
            for t in parsed.get("team") or []]
    _run_many(conn, "INSERT INTO match_stats (run_id, event_id, skin, period, period_key, group_title, "
                    "stat_type, stat_title, home_value, away_value, is_percent, captured_at) VALUES "
                    "(:r, :e, :s, :p, :pk, :g, :st, :t, :h, :a, :pc, :at)", team)
    names = _run_sql(conn, "SELECT home_name, away_name FROM events WHERE event_id = :e",
                     {"e": event_id}).fetchone()
    home, away = ((names[0] or "").strip().lower(), (names[1] or "").strip().lower()) if names else ("", "")

    def side(title, idx):
        t = (title or "").strip().lower()
        return "HOME" if t and t == home else "AWAY" if t and t == away else ("HOME" if idx == 0 else "AWAY")

    players = [{"r": run_id, "e": event_id, "s": skin, "sd": side(x.get("team_title"), x.get("tab_index")),
                "tt": x.get("team_title"), "pid": x.get("player_id"), "pn": x.get("player_name"),
                "sc": x.get("stat_code"), "stt": x.get("stat_title"), "v": x.get("value"), "at": when}
               for x in parsed.get("players") or []]
    _run_many(conn, "INSERT INTO player_stats (run_id, event_id, skin, side, team_title, player_id, "
                    "player_name, stat_code, stat_title, value, captured_at) VALUES "
                    "(:r, :e, :s, :sd, :tt, :pid, :pn, :sc, :stt, :v, :at)", players)
    conn.commit()
    return len(team), len(players)


def give_up_results(conn, run_id, skin: str, *, days: float = 7.0,
                    at: Optional[str] = None) -> List[str]:
    """Matches that started more than ``days`` ago and still have no result: the source
    never resolved them (postponed, cancelled, or not in its statistics). Mark them
    ``result_status = -1`` so they stop being asked every run, and log a ``result``
    coverage row of ``not_offered``. ``run_id`` may be a callable that makes the run on
    demand. Returns the event ids given up on."""
    rows = _run_sql(conn, "SELECT event_id, start_time FROM events WHERE result_status IS NULL "
                          "AND away_team_id IS NOT NULL AND start_time IS NOT NULL", {}).fetchall()
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    ids = [r[0] for r in rows if (_parse_ts(r[1]) or datetime.now(timezone.utc)) < cutoff]
    if ids and callable(run_id):      # a run row is only created when there is something to log
        run_id = run_id()
    for eid in ids:
        _run_sql(conn, "UPDATE events SET result_status = -1 WHERE event_id = :e AND result_status IS NULL",
                 {"e": eid})
        _run_sql(conn, "INSERT INTO coverage (run_id, event_id, skin, dataset, subject, period, status, captured_at) "
                       "VALUES (:r, :e, :s, 'result', NULL, NULL, 'not_offered', :at)",
                 {"r": run_id, "e": eid, "s": skin, "at": _ts_for(conn, at)})
    conn.commit()
    return ids


def give_up_event(conn, run_id, event_id: str, skin: str, *, at: Optional[str] = None) -> None:
    """Close one match out now as unresolved (``result_status = -1`` + a ``result`` coverage row of
    ``not_offered``) — what ``give_up_results`` does after a week, for a match a person knows the
    source does not cover."""
    _run_sql(conn, "UPDATE events SET result_status = -1 WHERE event_id = :e AND result_status IS NULL",
             {"e": str(event_id)})
    _run_sql(conn, "INSERT INTO coverage (run_id, event_id, skin, dataset, subject, period, status, captured_at) "
                   "VALUES (:r, :e, :s, 'result', NULL, NULL, 'not_offered', :at)",
             {"r": run_id, "e": str(event_id), "s": skin, "at": _ts_for(conn, at)})
    conn.commit()


def record_result(conn, event_id, *, stat_game_id=None, score_home=None,
                  score_away=None, winner=None, status=None, at=None) -> None:
    """Write a match's statisticfeed result onto the event. Captures
    ``stat_game_id`` whenever seen; stamps final score/winner/status only on
    ``status == 3`` (finished) — which removes it from ``events_needing_results``."""
    if _is_orm(conn):
        from . import store_fallback, store_orm
        kwargs = dict(stat_game_id=stat_game_id, score_home=score_home,
                      score_away=score_away, winner=winner, status=status, at=at)
        try:
            out = store_orm.record_result(conn, event_id, **kwargs)
        except Exception as exc:  # noqa: BLE001
            payload = {"event_id": str(event_id), **kwargs}
            mirror = store_fallback.recover_write_failure("result", exc, payload)
            if mirror is not None:
                return None
            raise
        store_fallback.maybe_finish_drain()
        return out
    sets, params = [], []
    if stat_game_id:
        sets.append("stat_game_id=?"); params.append(str(stat_game_id))
    if status == 3:
        row = conn.execute("SELECT sport_id FROM events WHERE event_id=?", (str(event_id),)).fetchone()
        if row and placeholder_flag(row[0], score_home, score_away):
            # A "finished" match with a placeholder score (0-0, 20-0 forfeit token) is not a
            # result: keep no score, and a status that says so (and stops it being asked again).
            score_home = score_away = winner = None
            status = RESULT_STATUS_VOID
        sets += ["final_score_home=?", "final_score_away=?", "winner=?",
                 "result_status=?", "result_captured_at=?"]
        params += [_as_int(score_home), _as_int(score_away), _as_int(winner),
                   3 if status == 3 else RESULT_STATUS_VOID, at]
    if not sets:
        return
    params.append(str(event_id))
    conn.execute(f"UPDATE events SET {', '.join(sets)} WHERE event_id=?", params)
    conn.commit()
    _fallback_after_write("result", {"event_id": str(event_id), "stat_game_id": stat_game_id,
                                     "score_home": score_home, "score_away": score_away,
                                     "winner": winner, "status": status, "at": at})


def list_jobs(conn, *, limit: int = 50, status: Optional[str] = None):
    if _is_orm(conn):
        from . import store_orm
        return store_orm.list_jobs(conn, limit=limit, status=status)
    if status:
        return conn.execute(
            "SELECT * FROM scraper_jobs WHERE status=? ORDER BY job_id DESC LIMIT ?",
            (status, limit),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM scraper_jobs ORDER BY job_id DESC LIMIT ?", (limit,)
    ).fetchall()


# --------------------------------------------------------------------------- #
# Quota monitoring + retention (the free-tier store must never go over again)  #
# --------------------------------------------------------------------------- #
def db_bytes(conn) -> Optional[int]:
    """The hosted store's size in bytes, read from the server itself.

    Postgres: ``pg_database_size(current_database())`` — the same number the
    provider's dashboard reports (which is what trips its size quota and its
    read-only restriction). SQLite (local store or fallback mirror): the file
    size via PRAGMA — no hosted quota, but keeping the quota pass observable
    locally is free. Returns None only when the size cannot be determined.
    """
    if _is_orm(conn):
        from . import store_orm
        return store_orm.db_bytes(conn)
    try:
        page_count = conn.execute("PRAGMA page_count").fetchone()
        page_size = conn.execute("PRAGMA page_size").fetchone()
        if page_count and page_size and page_count[0] and page_size[0]:
            return int(page_count[0]) * int(page_size[0])
    except Exception:  # noqa: BLE001 — a dead/unopenable store has no readable size
        pass
    return None


def _prune_expired_sqlite(conn, *, days: float, batch: int) -> Dict[str, int]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    old_ids = [r["event_id"] for r in conn.execute(
        "SELECT event_id FROM events "
        "WHERE start_time IS NOT NULL AND start_time < ? LIMIT ?",
        (cutoff, batch),
    ).fetchall()]
    return _prune_delete(conn, old_ids)


def _prune_delete(conn, event_ids: List[str]) -> Dict[str, int]:
    """Delete every per-event fact row for the given events. The events row
    itself is KEPT — it carries the final result / grade anchor. Runs inside
    the caller's transaction; caller commits."""
    if not event_ids:
        return {t: 0 for t in ("odds_snapshots", "event_states", "period_scores",
                               "h2h_period_scores", "h2h_games", "statistics",
                               "sub_games", "match_stats", "player_stats", "events_pruned")}
    ph = ",".join("?" for _ in event_ids)
    params = list(event_ids)
    out: Dict[str, int] = {}
    for table in ("odds_snapshots", "event_states", "period_scores",
                  "statistics", "sub_games", "coverage", "match_stats", "player_stats"):
        cur = conn.execute(f"DELETE FROM {table} WHERE event_id IN ({ph})", params)
        out[table] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    # h2h_period_scores references h2h_games — children first.
    cur = conn.execute(
        f"DELETE FROM h2h_period_scores WHERE h2h_game_id IN "
        f"(SELECT id FROM h2h_games WHERE event_id IN ({ph}))", params)
    out["h2h_period_scores"] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    cur = conn.execute(f"DELETE FROM h2h_games WHERE event_id IN ({ph})", params)
    out["h2h_games"] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    out["events_pruned"] = len(event_ids)
    return out


def prune_expired(conn, *, days: float = 7.0, batch: int = 2000,
                  commit: bool = True) -> Dict[str, int]:
    """Retention pass: delete per-event fact rows for events whose start_time
    is older than ``days`` — the quota-killer table (odds tick history) first
    among them. The `events` rows themselves are kept (final scores/results
    live there). Batched: one call prunes at most ``batch`` events, so a
    backlog prunes over several passes without a long-locking mega-DELETE.

    Returns deleted-row counts per table (``events_pruned`` = events processed).
    On Postgres the caller's transaction may need an explicit commit depending
    on how the connection was opened; ``commit=True`` commits here.
    """
    if _is_orm(conn):
        from . import store_orm
        return store_orm.prune_expired(conn, days=days, batch=batch, commit=commit)
    out = _prune_expired_sqlite(conn, days=days, batch=batch)
    if commit:
        conn.commit()
    return out


def prune_counts(conn, *, days: float = 7.0) -> Dict[str, int]:
    """Dry-run companion to ``prune_expired``: how many rows WOULD be deleted
    per table (same event selection, nothing modified)."""
    if _is_orm(conn):
        from . import store_orm
        return store_orm.prune_counts(conn, days=days)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    tables = ("odds_snapshots", "event_states", "period_scores", "statistics",
              "sub_games", "h2h_games", "coverage", "match_stats", "player_stats")
    out: Dict[str, int] = {}
    for table in tables:
        row = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE event_id IN "
            f"(SELECT event_id FROM events WHERE start_time IS NOT NULL AND start_time < ?)",
            (cutoff,),
        ).fetchone()
        out[table] = int(row[0]) if row else 0
    row = conn.execute(
        "SELECT COUNT(*) FROM h2h_period_scores WHERE h2h_game_id IN "
        "(SELECT id FROM h2h_games WHERE event_id IN "
        "(SELECT event_id FROM events WHERE start_time IS NOT NULL AND start_time < ?))",
        (cutoff,),
    ).fetchone()
    out["h2h_period_scores"] = int(row[0]) if row else 0
    row = conn.execute(
        "SELECT COUNT(*) FROM events WHERE start_time IS NOT NULL AND start_time < ?",
        (cutoff,),
    ).fetchone()
    out["events"] = int(row[0]) if row else 0
    return out


def reset_all(conn) -> Dict[str, Any]:
    """Delete EVERY row of every table (the schema is kept), including events, teams, leagues
    and — on a local mirror — the replay outbox, so a wiped remote cannot be refilled from it.
    Postgres: one ``TRUNCATE … RESTART IDENTITY CASCADE``; SQLite: per-table ``DELETE``.
    The migration bookkeeping table is left alone. Returns ``{"tables": [...]}``."""
    skip = {"alembic_version"}
    if _is_orm(conn):
        from sqlalchemy import text as _t
        if conn.dialect.name == "postgresql":
            tabs = [r[0] for r in conn.execute(_t("SELECT tablename FROM pg_tables WHERE schemaname='public'"))
                    if r[0] not in skip]
            if tabs:
                conn.execute(_t("TRUNCATE " + ", ".join(f'"{t}"' for t in tabs) + " RESTART IDENTITY CASCADE"))
        else:
            tabs = [r[0] for r in conn.execute(_t("SELECT name FROM sqlite_master WHERE type='table' "
                                                  "AND name NOT LIKE 'sqlite_%'")) if r[0] not in skip]
            conn.execute(_t("PRAGMA foreign_keys=OFF"))
            for t in tabs:
                conn.execute(_t(f'DELETE FROM "{t}"'))
            conn.execute(_t("PRAGMA foreign_keys=ON"))
        conn.commit()
        return {"tables": tabs}
    tabs = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                       "AND name NOT LIKE 'sqlite_%'") if r[0] not in skip]
    conn.execute("PRAGMA foreign_keys = OFF")
    for t in tabs:
        conn.execute(f'DELETE FROM "{t}"')
    conn.commit()
    conn.execute("PRAGMA foreign_keys = ON")
    return {"tables": tabs}


def truncate_facts(conn) -> Dict[str, Any]:
    """Reset all fact/run history at once (see store_orm.truncate_facts):
    the storage reset of last resort — dimensions and the `events` rows
    (final results / grade anchors) always survive. Used by the quota pass's
    hard-reset escalation when a store is past its provider limit, and by
    `quota --truncate-facts` for the operator. Single statement on Postgres
    (the FK catalog rule requires referenced + referencing tables together),
    per-table DELETEs on SQLite."""
    if _is_orm(conn):
        from . import store_orm
        return store_orm.truncate_facts(conn)
    tables = ("odds_snapshots", "event_states", "period_scores", "statistics",
              "sub_games", "coverage", "match_stats", "player_stats", "h2h_period_scores",
              "h2h_games", "scrape_runs")
    out: Dict[str, Any] = {"tables": list(tables), "deleted": {}}
    for table in tables:
        cur = conn.execute(f"DELETE FROM {table}")
        out["deleted"][table] = max(cur.rowcount or 0, 0)
    conn.commit()
    out["truncated"] = True
    return out
