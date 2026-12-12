"""BetB2B family CLI — drive the scraper from the command line.

Subcommands:

* ``scrape``  — live hybrid scrape (bootstrap browser through proxy + poll feeds)
* ``info``    — print skin config + scraper state
* ``skins``   — list available skins
* ``probe``   — quick connectivity probe (no extraction; verifies proxy + cookies)
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Pick up DATABASE_URL / BETB2B_* from src/sites/betb2b/.env (or repo-root .env) (gitignored) if present.
# Real environment variables win (override=False).
# Skipped under pytest (a real .env must not leak into tests) or BETB2B_NO_DOTENV=1.
try:
    if "pytest" in sys.modules or os.environ.get("BETB2B_NO_DOTENV"):
        raise ImportError
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)  # src/sites/betb2b/.env
    load_dotenv(Path(__file__).resolve().parents[4] / ".env", override=False)  # repo root
except ImportError:  # python-dotenv is optional here
    pass

def _env(name: str, default, cast=str):
    """Default for a CLI option from ``$name`` (e.g. set in .env), else ``default``."""
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return cast(raw)
    except ValueError:
        return default


_VALID_ACTIONS = ("list_live", "list_prematch", "list_all", "raw_capture", "sports_short", "top_champs")

# Friendly betting-vocabulary words → canonical action. Both the positional
# ``status`` and ``--action`` accept either form (e.g. ``scrape linebet live``
# or ``--action list_live``).
_STATUS_ALIASES = {
    "live": "list_live", "inplay": "list_live", "in-play": "list_live",
    "scheduled": "list_prematch", "prematch": "list_prematch", "pre": "list_prematch",
    "all": "list_all", "both": "list_all",
    # canonical forms pass straight through
    **{a: a for a in _VALID_ACTIONS},
}
# The words a positional first-arg could be if the user gave only a status
# (``scrape live``) rather than a skin.
_STATUS_WORDS = frozenset(_STATUS_ALIASES)


def _resolve_action(word: str) -> str:
    """Map a friendly/canonical status word to a canonical action, or raise."""
    key = (word or "").strip().lower()
    if key not in _STATUS_ALIASES:
        raise ValueError(
            f"unknown status {word!r} — use one of: "
            f"live, scheduled, all (or {', '.join(_VALID_ACTIONS)})"
        )
    return _STATUS_ALIASES[key]


def _reconcile_scrape_target(
    skin_pos: Optional[str], status_pos: Optional[str],
    skin_flag: str, action_flag: str,
) -> "tuple[str, str]":
    """Fold the easy positional form into effective (skin, action).

    Positionals win over flags. A lone status word (``scrape live``) lands in
    ``skin_pos`` — shift it to the status slot. Raises ``ValueError`` on an
    unknown status word.
    """
    if skin_pos and status_pos is None and skin_pos.lower() in _STATUS_WORDS:
        skin_pos, status_pos = None, skin_pos
    skin = skin_pos or skin_flag
    action = _resolve_action(status_pos if status_pos else action_flag)
    return skin, action


def _resolve_skins(skin_token: str, *, all_skins: bool = False) -> List[str]:
    """Expand a skin token into a list. ``--all-skins`` → every available skin;
    otherwise a comma-separated list (``linebet,melbet``) → one entry each.
    Order preserved, de-duplicated. Running several skins into one ``--db``
    is what powers cross-skin odds comparison (they share event ids)."""
    if all_skins:
        return _list_skins()
    seen: dict[str, None] = {}
    for s in (skin_token or "").split(","):
        s = s.strip()
        if s:
            seen.setdefault(s, None)
    return list(seen) or ["linebet"]


def _skins_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "skins"


def _list_skins() -> List[str]:
    skins_dir = _skins_dir()
    if not skins_dir.is_dir():
        return []
    return sorted(p.stem for p in skins_dir.glob("*.yaml"))


def _describe_store(path: str) -> str:
    """Store target for log lines — remote URLs shown without credentials."""
    from urllib.parse import urlsplit
    url = os.environ.get("DATABASE_URL")
    mode = (os.environ.get("BETB2B_STORE_MODE") or "auto").lower()
    if url and mode != "local":
        u = urlsplit(url)
        return f"{u.scheme}://{u.hostname or ''}{u.path} (remote, mode={mode})"
    return path


def db_path() -> str:
    from src.sites.betb2b.service import db_path as _p
    return _p()


async def _fallback_fetch(failed_ids, fallback_skins, args, db_target, primary: str) -> None:
    """Retry ids that failed on the primary skin against other skins, in order.

    Event ids are identical across skins, so a GetGameZip the primary skin
    dropped can be served by another. Each recovered batch is stored under the
    skin that actually served it (odds margins differ per brand). Best-effort.
    """
    from src.sites.betb2b import BetB2BScraper
    from src.sites.betb2b.extraction.models import BetB2BScrapeResult
    from src.sites.betb2b.store import persist_result

    print(f"  [{primary}] {len(failed_ids)} ids failed to fetch"
          + (f" — trying fallback skins: {', '.join(fallback_skins)}" if fallback_skins
             else " (set --fallback-skins / $BETB2B_FALLBACK_SKINS to recover them elsewhere)"),
          file=sys.stderr)
    remaining = list(failed_ids)
    for name in fallback_skins:
        if not remaining:
            break
        try:
            skin = _load_skin(name)
            async with BetB2BScraper(skin, sport=args.sport, direct=True) as sc:
                events = await sc.fetch_events(remaining)
            got = {str(e.event_id) for e in events}
            remaining = [i for i in remaining if i not in got]
            print(f"  [{name}] recovered {len(got)} of the failed ids", file=sys.stderr)
            if events and db_target:
                result = BetB2BScrapeResult(skin=skin.name, action=args.action,
                                            url=skin.base_url, events=events).to_dict()
                persist_result(result, db_target)
        except Exception as exc:  # noqa: BLE001
            print(f"  [{name}] WARNING: fallback failed: {exc}", file=sys.stderr)
    if remaining:
        print(f"  [{primary}] {len(remaining)} ids still unfetched after fallbacks "
              f"(they stay unstored and will be retried next run)", file=sys.stderr)


def store_probe_state(ids, db_target, dataset):
    from src.sites.betb2b.store import probe_state
    return probe_state(ids, db_target, dataset)


async def _backfill_stat_ids(scraper, db_target: str, skin_name: str) -> None:
    """Resolve the statisticfeed id for stored events that lack one (stored
    before stat ids were captured). Self-healing: a bounded batch per run."""
    from src.sites.betb2b import store
    conn = store.init_db(db_target)
    try:
        ids = store.events_missing_stat_id(conn)
    finally:
        conn.close()
    if not ids:
        return
    sem = asyncio.Semaphore(scraper.concurrency)
    found = []
    answered_none = []     # the source answered "no data": remembered so it is not asked again today
    state = {"streak": 0, "tripped": False}
    scraper._direct_block_seen = False   # one challenge = one guard block, not one per reply in flight

    async def _one(eid):
        if state["tripped"]:
            return
        async with sem:
            if state["tripped"]:
                return
            res, errored = await scraper.fetch_result_checked(eid)
        if scraper._direct_block_seen:      # a sibling already recorded this block; stop the batch
            if not state["tripped"]:
                state["tripped"] = True
                print(f"  [{skin_name}] stat id backfill: guard blocked the endpoint — the rest "
                      "of the batch is left to another run", file=sys.stderr)
            return
        state["streak"] = state["streak"] + 1 if errored else 0
        if state["streak"] >= 6 and not state["tripped"]:
            state["tripped"] = True
            print(f"  [{skin_name}] stat id backfill: site unreachable, stopping early",
                  file=sys.stderr)
        if res and res.get("stat_game_id"):
            found.append((eid, res))
        elif not errored:
            answered_none.append(eid)

    await asyncio.gather(*[_one(e) for e in ids])
    conn = store.init_db(db_target)
    try:
        with store.batched(conn):
            at = datetime.now(timezone.utc).isoformat()
            for eid, res in found:
                store.record_result(conn, eid, stat_game_id=res["stat_game_id"],
                                    score_home=res.get("score_home"), score_away=res.get("score_away"),
                                    winner=res.get("winner"), status=res.get("status"), at=at)
            if found or answered_none:
                rid = store.begin_backfill_run(conn, skin_name, "backfill_stat_ids", at=at)
                for eid, _ in found:
                    store.record_coverage(conn, rid, eid, skin_name, "stat_id", "offered", at=at)
                for eid in answered_none:
                    store.record_coverage(conn, rid, eid, skin_name, "stat_id", "not_offered", at=at)
    finally:
        conn.close()
    print(f"  [{skin_name}] stat ids backfilled: {len(found)}/{len(ids)} "
          f"({len(answered_none)} have none at the source; asked again after 24h)", file=sys.stderr)


async def _backfill_h2h(scraper, db_target: str, skin_name: str) -> None:
    """Fetch H2H for stored upcoming events that have none. H2H is requested once
    when a match is first stored; failures were never retried, so most stored
    matches had none. A bounded batch per run; an event the source answered
    "no H2H" for waits a day before it is asked again."""
    from src.sites.betb2b import store
    from src.sites.betb2b.extraction.models import Event, Sport
    conn = store.init_db(db_target)
    try:
        ids = store.events_missing_h2h(conn)
    finally:
        conn.close()
    if not ids:
        return
    stubs = [Event(event_id=i, sport=Sport.OTHER, competition="", home="", away="") for i in ids]
    await scraper._enrich_with_h2h(stubs)
    at = datetime.now(timezone.utc).isoformat()
    conn = store.init_db(db_target)
    got = 0
    try:
        with store.batched(conn):
            run_id = store.begin_backfill_run(conn, skin_name, "backfill_h2h", at=at)
            for ev in stubs:
                if ev.h2h_data is not None and ev.h2h_data.game_shorts:
                    store.record_h2h(conn, run_id, ev.event_id, skin_name, ev.h2h_data.to_dict(),
                                     "offered", at=at)
                    got += 1
                elif ev.h2h_status in ("ok", "none"):
                    store.record_h2h(conn, run_id, ev.event_id, skin_name, None, "not_offered", at=at)
                elif ev.h2h_status == "failed":
                    store.record_h2h(conn, run_id, ev.event_id, skin_name, None, "fetch_failed", at=at)
                # h2h_status None: the batch stopped before this one — not attempted, retried next run
    finally:
        conn.close()
    print(f"  [{skin_name}] h2h backfilled: {got}/{len(ids)}", file=sys.stderr)


def _guard_state(guard) -> dict:
    """What the security guard currently knows about this skin (for `probe`)."""
    try:
        left, last = guard.ledger.cooldown_left(guard.site)
        st = guard.ledger.state(guard.site)
        return {"site": guard.site, "cooldown_seconds_left": round(left),
                "last_block": last.value if last else st.last_type,
                "consecutive_blocks": st.consecutive_blocks, "browser_tier": st.browser_tier}
    except Exception:  # noqa: BLE001 — diagnostics must never fail the probe
        return {}


async def _update_results(scraper, db_target: str, skin_name: str, *,
                          limit: int = 200) -> None:
    """Score updates for stored matches that should have finished: fetch their
    final result (statisticfeed ``v1/Game``) and record it with its per-period
    scores. Matches the source never resolves within a week are marked unresolved
    (``result_status = -1``, a ``result`` coverage row) so they stop being asked.
    Best-effort — the only re-fetch a stored match gets."""
    from src.sites.betb2b import store
    try:
        at = datetime.now(timezone.utc).isoformat()
        conn = store.init_db(db_target)
        run = {}
        try:
            def run_id():
                if "id" not in run:
                    run["id"] = store.begin_backfill_run(conn, skin_name, "results", at=at)
                return run["id"]

            gave_up = store.give_up_results(conn, run_id, skin_name, at=at)
            pending = store.events_needing_results(conn, limit=limit)
        finally:
            conn.close()
        if gave_up:
            print(f"  [{skin_name}] results: {len(gave_up)} matches unresolved by the source after "
                  f"7 days — marked, no longer asked", file=sys.stderr)
        await _record_pending_results(scraper, db_target, skin_name, pending)
        await _backfill_period_scores(scraper, db_target, skin_name)
        await _backfill_match_stats(scraper, db_target, skin_name)
    except Exception as exc:  # noqa: BLE001
        print(f"  [{skin_name}] WARNING: results update failed: {exc}", file=sys.stderr)


async def _capture_live_results(scraper, db_target: str, skin_name: str, *,
                                min_age_seconds: float = 9000.0) -> None:
    """Scrape the live board, record each live match's score into ``event_states``, then
    promote the last-seen live score to a final result for finished matches the retained
    results feed never resolves (minor leagues). Direct feed only — no pages, so it is
    allowed on a geo-restricted machine. See :func:`store.promote_live_results`."""
    from src.sites.betb2b import store
    try:
        # Lean capture: scores come from the live board itself; skip the heavy per-event
        # H2H / stats / stat-id enrichment (the stricter statisticfeed endpoints) so this
        # stays cheap enough for a short cadence. Restore the flags afterwards.
        feats = scraper.skin.features
        saved = {k: feats.get(k, True) for k in ("h2h", "stats", "stat_ids")}
        for k in saved:
            feats[k] = False
        try:
            result = await scraper.scrape(action="list_live")   # already a BetB2BScrapeResult dict
        finally:
            feats.update(saved)
        events = (result or {}).get("events") or []
        live_ids = {str(e.get("event_id")) for e in events if e.get("event_id")}
        if events:
            store.persist_result(result, db_target)
        at = datetime.now(timezone.utc).isoformat()
        conn = store.init_db(db_target)
        try:
            promoted = store.promote_live_results(
                conn, skin_name, currently_live_ids=live_ids,
                min_age_seconds=min_age_seconds, at=at)
        finally:
            conn.close()
        print(f"  [{skin_name}] live-capture: {len(live_ids)} live scores recorded → "
              f"{promoted} finished match(es) scored from the live board", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 — best-effort, like the other passes
        print(f"  [{skin_name}] WARNING: live capture failed: {exc}", file=sys.stderr)


async def _record_pending_results(scraper, db_target: str, skin_name: str, pending) -> None:
    """Fetch and record the final result (and per-period scores) of the matches that are due."""
    from src.sites.betb2b import store
    if not pending:
        return
    sem = asyncio.Semaphore(scraper.concurrency)
    out = []
    halted = False    # a challenge stops the batch: one guard incident, not one per reply in flight
    scraper._direct_block_seen = False

    async def _one(eid, stat_id):
        nonlocal halted
        if halted:
            return
        async with sem:
            if halted:
                return
            res = await scraper.fetch_result(stat_id or eid)
        if scraper._direct_block_seen:      # a sibling already recorded this block; stop the batch
            if not halted:
                halted = True
                print(f"  [{skin_name}] results: guard blocked the endpoint — the rest of the "
                      "batch is left to another run", file=sys.stderr)
            return
        if res:
            out.append((eid, res))

    await asyncio.gather(*[_one(e, sid) for e, sid in pending])
    at = datetime.now(timezone.utc).isoformat()
    conn = store.init_db(db_target)
    periods = 0
    got = {eid for eid, _ in out}
    try:
        with store.batched(conn):
            rid = None
            for eid, res in out:
                store.record_result(
                    conn, eid, stat_game_id=res.get("stat_game_id"),
                    score_home=res.get("score_home"), score_away=res.get("score_away"),
                    winner=res.get("winner"), status=res.get("status"), at=at)
                if res.get("status") == 3:
                    if rid is None:
                        rid = store.begin_backfill_run(conn, skin_name, "results", at=at)
                    periods += store.record_period_results(
                        conn, rid, eid, skin_name, res.get("periods") or [], at=at)
                    store.record_coverage(conn, rid, eid, skin_name, "result", "offered", at=at)
            # The source answered "no result yet" (204) for these. Mark them so the
            # re-ask backoff stops re-probing the stale tail every run. Skip when a
            # block halted the batch — a block is not "no data".
            no_data = [] if halted else [e for e, _ in pending if e not in got]
            if no_data:
                if rid is None:
                    rid = store.begin_backfill_run(conn, skin_name, "results", at=at)
                store.record_results_no_data(conn, rid, no_data, skin_name, at=at)
    finally:
        conn.close()
    done = sum(1 for _, r in out if r.get("status") == 3)
    print(f"  [{skin_name}] results: {len(pending)} pending → {done} finished recorded "
          f"({periods} period scores)", file=sys.stderr)


async def _backfill_match_stats(scraper, db_target: str, skin_name: str) -> None:
    """Team and player statistics for finished matches. The feed has nothing to count before a
    match, so this runs after the results pass: finished matches with no statistics stored are
    fetched; a match the source has none for is marked (``match_stats`` coverage, not_offered)
    and asked again after 24 h for a week; a failed request is retried next run."""
    from src.sites.betb2b import store
    conn = store.init_db(db_target)
    try:
        todo = store.events_missing_match_stats(conn)
    finally:
        conn.close()
    if not todo:
        return
    sem = asyncio.Semaphore(scraper.concurrency)
    out = []
    halted = False    # a challenge stops the batch: one guard incident, not one per reply in flight
    scraper._direct_block_seen = False

    async def _one(eid, stat_id):
        nonlocal halted
        if halted:
            return
        async with sem:
            if halted:
                return
            parsed, errored = await scraper.fetch_match_stats_checked(stat_id or eid)
        if scraper._direct_block_seen:      # a sibling already recorded this block; stop the batch
            if not halted:
                halted = True
                print(f"  [{skin_name}] match statistics: guard blocked the endpoint — the rest "
                      "of the batch is left to another run", file=sys.stderr)
            return
        if not errored:
            out.append((eid, parsed))

    await asyncio.gather(*[_one(e, sid) for e, sid in todo])
    at = datetime.now(timezone.utc).isoformat()
    conn = store.init_db(db_target)
    got = team = players = 0
    try:
        with store.batched(conn):
            rid = store.begin_backfill_run(conn, skin_name, "backfill_match_stats", at=at)
            for eid, parsed in out:
                if parsed:
                    t, p = store.record_match_stats(conn, rid, eid, skin_name, parsed, at=at)
                    team += t
                    players += p
                    got += 1
                store.record_coverage(conn, rid, eid, skin_name, "match_stats",
                                      "offered" if parsed else "not_offered", at=at)
    finally:
        conn.close()
    print(f"  [{skin_name}] match statistics: {got}/{len(todo)} matches ({team} team rows, "
          f"{players} player rows)", file=sys.stderr)


async def _backfill_period_scores(scraper, db_target: str, skin_name: str) -> None:
    """Quarter/half scores for finished matches that have a final score but none of their
    periods (resolved before the results pass stored them). A match the source gives no
    periods for is marked so it is not asked again; a failed request is retried next run."""
    from src.sites.betb2b import store
    conn = store.init_db(db_target)
    try:
        todo = store.events_missing_period_scores(conn)
    finally:
        conn.close()
    if not todo:
        return
    sem = asyncio.Semaphore(scraper.concurrency)
    out = []
    halted = False    # a challenge stops the batch: one guard incident, not one per reply in flight
    scraper._direct_block_seen = False

    async def _one(eid, stat_id):
        nonlocal halted
        if halted:
            return
        async with sem:
            if halted:
                return
            res, errored = await scraper.fetch_result_checked(stat_id or eid)
        if scraper._direct_block_seen:      # a sibling already recorded this block; stop the batch
            if not halted:
                halted = True
                print(f"  [{skin_name}] period scores: guard blocked the endpoint — the rest "
                      "of the batch is left to another run", file=sys.stderr)
            return
        if not errored:
            out.append((eid, res))

    await asyncio.gather(*[_one(e, sid) for e, sid in todo])
    at = datetime.now(timezone.utc).isoformat()
    conn = store.init_db(db_target)
    added = found = 0
    try:
        with store.batched(conn):
            rid = store.begin_backfill_run(conn, skin_name, "backfill_periods", at=at)
            for eid, res in out:
                n = store.record_period_results(conn, rid, eid, skin_name,
                                                (res or {}).get("periods") or [], at=at)
                added += n
                found += 1 if n else 0
                store.record_coverage(conn, rid, eid, skin_name, "result_periods",
                                      "offered" if n else "not_offered", at=at)
    finally:
        conn.close()
    print(f"  [{skin_name}] period scores backfilled: {found}/{len(todo)} matches ({added} periods)",
          file=sys.stderr)


def _load_skin(name: str):
    from src.sites.betb2b.config import BetB2BSkinConfig

    skin_path = _skins_dir() / f"{name}.yaml"
    if not skin_path.exists():
        raise FileNotFoundError(
            f"No skin YAML for {name!r} at {skin_path}. "
            f"Available skins: {_list_skins()}"
        )
    return BetB2BSkinConfig.from_yaml(skin_path)


def _build_proxy_manager_from_env():
    """Build a ProxyManager from BETB2B_PROXY_URL + BETB2B_PROXY_USER/PASS env."""
    from src.network.proxy import build_proxy_manager

    proxy_url = os.environ.get("BETB2B_PROXY_URL")
    if not proxy_url:
        return None

    user = os.environ.get("BETB2B_PROXY_USER")
    pw = os.environ.get("BETB2B_PROXY_PASS")
    if user and pw and "@" not in proxy_url:
        # Inject creds into the URL.
        from urllib.parse import urlparse, urlunparse

        p = urlparse(proxy_url)
        netloc = f"{user}:{pw}@{p.hostname}"
        if p.port:
            netloc += f":{p.port}"
        proxy_url = urlunparse(p._replace(netloc=netloc))

    country = os.environ.get("BETB2B_PROXY_COUNTRY", "")  # optional; no gate by default
    endpoint_id = os.environ.get("BETB2B_PROXY_ID", "proxy")
    skin_domain_hint = os.environ.get("BETB2B_PROXY_DOMAIN", "*")

    return build_proxy_manager({
        "endpoints": [
            {"id": endpoint_id, "url": proxy_url,
             "country": country, "source": "ngrok"},
        ],
        "routing": [
            {"pattern": f"*.{skin_domain_hint}", "target": endpoint_id},
        ],
    }), endpoint_id


class BetB2BCLI:
    def __init__(self) -> None:
        self.parser = self._build_parser()

    def _build_parser(self) -> argparse.ArgumentParser:
        parser = argparse.ArgumentParser(
            prog="betb2b",
            description=(
                "Hybrid cookie-harvest + httpx-poll scraper for the "
                "BetB2B / 1xbet family of bookmakers."
            ),
        )
        parser.add_argument("--verbose", "-v", action="store_true", help="DEBUG logging")
        parser.add_argument("--quiet", "-q", action="store_true", help="ERROR-only logging")

        sub = parser.add_subparsers(dest="command", required=True)

        # scrape
        scrape = sub.add_parser(
            "scrape", help="Live hybrid scrape through proxy",
            description="Scrape a skin. Easy form: `scrape <skin> <live|scheduled|all>` "
                        "(e.g. `scrape linebet live`). The --skin/--action flags still work.",
        )
        # Easy positional form: `scrape linebet live`. Both optional; a lone
        # status word (`scrape live`) is understood too. These override the
        # --skin/--action flags below when given.
        scrape.add_argument("skin_pos", nargs="?", default=None, metavar="skin",
                            help="Skin name, or comma-list for several "
                                 "(linebet,melbet,helabet). Default: linebet.")
        scrape.add_argument("status_pos", nargs="?", default=None, metavar="status",
                            help="live | scheduled | all (positional). Default: live.")
        scrape.add_argument("--skin", "-s", default=_env("BETB2B_SKIN", "linebet"),
                            help="Skin name, or comma-list (default: linebet)")
        scrape.add_argument("--all-skins", action="store_true",
                            help="Scrape every available skin (into one --db for "
                                 "cross-skin comparison)")
        scrape.add_argument("--action", "-a", default=_env("BETB2B_ACTION", "list_live"),
                            help="Scrape action — live/scheduled/all or "
                                 f"{'/'.join(_VALID_ACTIONS)} (default: list_live)")
        scrape.add_argument("--sport", default=_env("BETB2B_SPORT", None),
                            help="Sport slug (e.g. basketball, football, ice-hockey, tennis, esports). "
                                 "Default: all sports.")
        scrape.add_argument("--sport-id", type=int, default=None,
                            help="Filter by sport SI id (Football=1, Basketball=3, …). "
                                 "Overrides --sport.")
        scrape.add_argument("--count", type=int, default=_env("BETB2B_COUNT", 50, int),
                            help="`count=` query param — number of events (default: 50)")
        scrape.add_argument("--timeout", type=float, default=_env("BETB2B_TIMEOUT", 120.0, float),
                            help="Hard cap on the scrape in seconds (default: 120)")
        scrape.add_argument("--settle", type=float, default=12.0,
                            help="Bootstrap SPA settle seconds (default: 12)")
        scrape.add_argument("--rate", type=int, default=_env("BETB2B_RATE", 30, int),
                            help="Rate limit per minute (default: 30)")
        scrape.add_argument("--no-live", action="store_true",
                            help="Skip the live scrape; just print what we'd do")
        scrape.add_argument("--output", "-o", default=None,
                            help="Write JSON result to this file (default: stdout)")
        scrape.add_argument("--pretty", action="store_true", help="Pretty-print JSON")
        scrape.add_argument("--json", action="store_true",
                            help="Print the full result JSON to stdout. By default only a short "
                                 "summary is printed; --output FILE writes the full JSON to a file.")
        scrape.add_argument("--compress", action="store_true",
                            help="gzip the --output file (a .gz suffix is added). "
                                 "Read it back with `betb2b view <file>`. Large "
                             "results (full odds) compress ~85-90%%.")
        scrape.add_argument("--db", default=None, nargs="?", const=None,
                            help="Odds store path. Persisting is ON by default into the "
                                 "local SQLite store ($BETB2B_DB_PATH or "
                                 "data/betb2b/odds.db); $DATABASE_URL / "
                                 "$BETB2B_STORE_MODE switch it to a remote DB. "
                                 "JSON output is unaffected.")
        scrape.add_argument("--no-db", action="store_true",
                            help="Don't persist this run to the odds store.")
        scrape.add_argument("--skip-processed", nargs="?", const=float("inf"), default=float("inf"),
                            type=float, metavar="SECONDS",
                            help="ON by default: never re-scrape a match this skin already stored "
                                 "(a match another skin stored is still fetched — brands price "
                                 "their own odds); with SECONDS, re-scrape it once older than "
                                 "that. Also skips matches already started. Live scrapes are "
                                 "never filtered (they update scores). Direct mode only; "
                                 "needs the store (not --no-db).")
        scrape.add_argument("--refetch", "--no-skip-processed", dest="refetch", action="store_true",
                            help="Turn skipping off: fetch every discovered match again, "
                                 "stored or not.")
        scrape.add_argument("--fallback-skins", default=_env("BETB2B_FALLBACK_SKINS", ""),
                            metavar="SKIN,SKIN",
                            help="If some matches fail to fetch (timeouts/blocks), retry just "
                                 "those ids on these skins in order (event ids are identical "
                                 "across skins). Each fallback result is stored under the skin "
                                 "that served it. Default: $BETB2B_FALLBACK_SKINS. Direct mode.")
        scrape.add_argument("--no-results", action="store_true",
                            help="Don't update final scores of finished stored matches "
                                 "after the scrape.")
        scrape.add_argument("--ingest", nargs="?", const="env", default=None,
                            help="POST results to scorewise-engine /api/ingest "
                                 "(one PredictRequest per scope). Value = engine URL, "
                                 "or omit for $SCOREWISE_ENGINE_URL. Auth: $SCOREWISE_API_KEY (x-api-key).")
        scrape.add_argument("--subgames", action="store_true",
                            help="Fetch each event's sub-games (quarters, halves, per-stat "
                                 "groups) with their own markets. ON by default; this flag "
                                 "is kept for scripts.")
        scrape.add_argument("--no-subgames", action="store_true",
                            help="Skip sub-games: only the main game's markets are stored "
                                 "(about 1 request per event instead of up to 12). Coverage "
                                 "records the periods as not_attempted.")
        scrape.add_argument("--direct", action="store_true",
                            help="Direct mode: browser+proxy-free discovery via "
                                 "GetSportsZip → GetChampZip → GetGameZip (no Playwright, "
                                 "no session cookies, no proxy). Faster + broader coverage.")

        # poll — scrape + persist on a loop so line-movement accumulates
        poll = sub.add_parser(
            "poll", help="Scrape + persist to the odds store on an interval",
            description="Repeatedly scrape a skin and persist to the SQLite odds "
                        "store so line movement accumulates. `poll linebet live` "
                        "is the easy form. Ctrl-C stops cleanly.",
        )
        poll.add_argument("skin_pos", nargs="?", default=None, metavar="skin",
                          help="Skin name or comma-list (linebet,melbet). Default: linebet.")
        poll.add_argument("status_pos", nargs="?", default=None, metavar="status",
                          help="live | scheduled | all (positional). Default: live.")
        poll.add_argument("--skin", "-s", default=_env("BETB2B_SKIN", "linebet"), help="Skin name or comma-list")
        poll.add_argument("--all-skins", action="store_true",
                          help="Poll every available skin each cycle (one shared --db)")
        poll.add_argument("--action", "-a", default=_env("BETB2B_ACTION", "list_live"),
                          help="live/scheduled/all or the canonical list_* action")
        poll.add_argument("--sport", default=_env("BETB2B_SPORT", None), help="Sport slug. Default: all sports.")
        poll.add_argument("--sport-id", type=int, default=None, help="Sport SI id (overrides --sport)")
        poll.add_argument("--interval", type=float, default=60.0,
                          help="Target seconds between cycle starts (default: 60). "
                               "If a scrape overruns it, the next starts immediately.")
        poll.add_argument("--cycles", type=int, default=0,
                          help="Stop after this many cycles (0 = unlimited)")
        poll.add_argument("--for", dest="for_seconds", type=float, default=0.0,
                          help="Stop after this many wall-clock seconds (0 = unlimited)")
        poll.add_argument("--db", default="data/betb2b/odds.db",
                          help="SQLite odds store path (default: data/betb2b/odds.db)")
        poll.add_argument("--count", type=int, default=_env("BETB2B_COUNT", 50, int), help="events `count=` param")
        poll.add_argument("--timeout", type=float, default=_env("BETB2B_TIMEOUT", 120.0, float), help="per-scrape hard cap (s)")
        poll.add_argument("--settle", type=float, default=12.0, help="SPA settle seconds")
        poll.add_argument("--rate", type=int, default=_env("BETB2B_RATE", 30, int), help="feed rate limit per minute")
        poll.add_argument("--subgames", action="store_true",
                          help="Fetch per-quarter/half sub-games each cycle (scoped "
                               "odds). Costs extra requests per event per cycle.")

        # info
        info = sub.add_parser("info", help="Print skin config + scraper state")
        info.add_argument("--skin", "-s", default=_env("BETB2B_SKIN", "linebet"), help="Skin name")
        info.add_argument("--sport", default=_env("BETB2B_SPORT", None),
                          help="Sport slug (e.g. basketball). Default: all sports.")

        # skins
        sub.add_parser("skins", help="List available skins")

        # sports
        sports = sub.add_parser("sports", help="List available per-sport scrapers")
        sports.add_argument("--verbose", "-v", action="store_true",
                            help="Show full sport config (DOM selectors, market overrides)")

        # reset — delete stored data (dry run unless --force)
        rs = sub.add_parser("reset", help="Delete stored data. Shows what WOULD go; nothing is "
                                          "deleted without --force")
        rs.add_argument("--db", nargs="?", const="", default=None,
                        help="Store path (default: $BETB2B_DB_PATH / DATABASE_URL if set)")
        rs.add_argument("--scope", choices=("all", "facts"), default="all",
                        help="all = every row, schema kept (default); facts = odds/state/H2H/runs "
                             "only, keeping events, teams and leagues")
        rs.add_argument("--local", action="store_true",
                        help="Act on the local SQLite file even if DATABASE_URL is set")
        rs.add_argument("--also-local", action="store_true",
                        help="With --scope all on a remote store: ALSO wipe the local copy and its "
                             "replay queue (otherwise the queue can refill the remote)")
        rs.add_argument("--force", action="store_true", help="Actually delete (otherwise a dry run)")

        # probe
        probe = sub.add_parser("probe", help="Connectivity probe — verify proxy + bootstrap")
        probe.add_argument("--skin", "-s", default=_env("BETB2B_SKIN", "linebet"), help="Skin name")
        probe.add_argument("--sport", default=_env("BETB2B_SPORT", None),
                           help="Sport slug to probe (e.g. basketball). Default: all sports.")
        probe.add_argument("--settle", type=float, default=12.0,
                           help="Bootstrap SPA settle seconds (default: 12)")
        probe.add_argument("--output", "-o", default=None,
                           help="Write JSON probe result to this file")

        # view
        view = sub.add_parser("view", help="Pretty-print a scrape output file (gzip or plain)")
        view.add_argument("path", help="Path to a JSON or JSON.gz output file")
        view.add_argument("--compact", action="store_true", help="Compact (unindented) JSON")
        view.add_argument("--decompress-to", default=None,
                          help="Instead of printing, write the decompressed JSON to this path")

        # schedule — long-running state-aware scheduler
        sch = sub.add_parser("schedule",
                             help="Run the state-aware scheduler: scheduled (prematch, skip-fresh) "
                                  "+ live passes on cadences. Browser+proxy-free (direct).")
        sch.add_argument("skin", nargs="?", default=_env("BETB2B_SKIN", "linebet"), help="Skin (default: linebet)")
        sch.add_argument("--sport", default=_env("BETB2B_SPORT", "basketball"), help="Sport slug (default: basketball)")
        sch.add_argument("--db", nargs="?", const="", default=None,
                         help="Store path (default: $BETB2B_DB_PATH / DATABASE_URL if set)")
        sch.add_argument("--scheduled-interval", type=float, default=10800.0,
                         help="Seconds between prematch passes (default: 10800 = 3h). <=0 disables.")
        sch.add_argument("--live-interval", type=float, default=15.0,
                         help="Seconds between live passes (default: 15). Set 0 to DISABLE the "
                              "live pass — 'scheduled-only' low-storage mode.")
        sch.add_argument("--results-interval", type=float, default=600.0,
                         help="Seconds between finished-match results passes (default: 600 = 10min). <=0 disables.")
        sch.add_argument("--quota-interval", type=float, default=3600.0,
                         help="Seconds between hosted-store quota-monitor passes (default: 3600 = 1h). <=0 disables.")
        sch.add_argument("--refresh-window", type=float, default=float("inf"),
                         help="Re-scrape a stored prematch match after this many seconds "
                              "(default inf = never; scores still update via the live + results passes)")
        sch.add_argument("--no-direct", action="store_true",
                         help="Use the browser/proxy path instead of direct mode")

        # quota — one-shot hosted-store size check (+ prune at the critical level)
        qt = sub.add_parser("quota",
                            help="Show the hosted store's size vs the provider limit "
                                 "(pg_database_size; local store = file size). With --prune, "
                                 "also delete odds/fact history older than the prune age "
                                 "regardless of level (dry-run by default prints counts only).")
        qt.add_argument("--db", nargs="?", const="", default=None,
                        help="Store path (default: $BETB2B_DB_PATH / DATABASE_URL if set)")
        qt.add_argument("--limit-mb", type=float, default=None,
                        help="Override the size limit in MB (default: $BETB2B_DB_LIMIT_MB / 500)")
        qt.add_argument("--warn-pct", type=float, default=None,
                        help="Override the warn level %% (default: $BETB2B_DB_WARN_PCT / 80)")
        qt.add_argument("--critical-pct", type=float, default=None,
                        help="Override the critical level %% (default: $BETB2B_DB_CRITICAL_PCT / 92)")
        qt.add_argument("--prune", action="store_true",
                        help="At the critical level (or always with --force), delete fact rows "
                             "for events older than --prune-days. The events rows (results) are kept.")
        qt.add_argument("--truncate-facts", action="store_true",
                        help="Reset ALL fact/run history in one statement (the storage reset of "
                             "last resort — reclaims reported size immediately). events, results, "
                             "and dimensions are kept. Requires --force; implied by --prune when "
                             "the store is over the limit.")
        qt.add_argument("--force", action="store_true",
                        help="With --prune: prune regardless of the reported level")
        qt.add_argument("--prune-days", type=float, default=None,
                        help="Prune events whose start_time is older than this many days "
                             "(default: $BETB2B_PRUNE_DAYS / 7)")
        qt.add_argument("--prune-batch", type=int, default=None,
                        help="Max events to prune in one pass (default: $BETB2B_PRUNE_BATCH / 2000)")

        # drain-outbox — explicit, out-of-persist replay of the local fallback outbox
        do = sub.add_parser(
            "drain-outbox",
            help="Replay the local fallback store's on-disk outbox into the primary "
                 "(DATABASE_URL) when it is writable. Closes the cross-process gap: a "
                 "short-lived launchd job that queued writes during an outage exits "
                 "before recovery, so those rows sit undrained until this is run "
                 "(an operator or boot step). Safe to re-run; replays carry each "
                 "payload's original timestamp.")
        do.add_argument("--db", nargs="?", const="", default=None,
                        help="Fallback store path (default: $BETB2B_FALLBACK_DB_PATH / "
                             "$BETB2B_DB_PATH / the service default)")

        # repair-data — one-off cleanup of rows stored before the data-quality rules
        rd = sub.add_parser("repair-data",
                            help="Clean rows stored before the data-quality rules: duplicate H2H games, "
                                 "placeholder (0-0 / 20-0) scores, 0-0 period rows, voided results, "
                                 "team aliases and the H2H 'kind' tag. Idempotent.")
        rd.add_argument("--db", nargs="?", const="", default=None,
                        help="Store path (default: $BETB2B_DB_PATH / DATABASE_URL if set)")

        # results — on-demand final scores, no odds scrape
        rs_ = sub.add_parser(
            "results", help="Fetch final results on demand (no odds scrape): --auto = every "
                            "finished match still without one, --event ID = just that match")
        rs_.add_argument("skin_pos", nargs="?", default=None, metavar="skin",
                         help="Skin to ask (default: $BETB2B_SKIN)")
        rs_.add_argument("--skin", "-s", default=_env("BETB2B_SKIN", "linebet"), help=argparse.SUPPRESS)
        rs_.add_argument("--sport", default=_env("BETB2B_SPORT", "basketball"))
        rs_.add_argument("--auto", action="store_true",
                         help="Every stored match that should have finished (2.5 h after start) "
                              "and has no result yet, plus their period scores and statistics")
        rs_.add_argument("--live", action="store_true",
                         help="Capture the live board (direct feed, no pages) and record live scores; "
                              "then promote the last-seen live score to a final result for finished "
                              "matches statisticfeed never resolves (minor leagues). Run it on a short "
                              "cadence so a game is seen live before it drops off the board.")
        rs_.add_argument("--event", action="append", default=[], metavar="ID",
                         help="Only this stored match (repeatable); ignores its age")
        rs_.add_argument("--set", action="append", default=[], metavar="ID=HOME-AWAY",
                         help="Fill a final score by hand for a stored match the source does not cover "
                              "(e.g. --set 758494093=62-64). Stored as a finished result, with a "
                              "'result_manual' coverage row so it is never mistaken for a source result")
        rs_.add_argument("--give-up", action="append", default=[], metavar="ID",
                         help="Close a stored match out as having no result at the source "
                              "(result_status -1, no longer asked) without waiting 7 days")
        rs_.add_argument("--limit", type=int, default=100000,
                         help="Max matches per --auto run (default: effectively all)")
        rs_.add_argument("--db", nargs="?", const="", default=None,
                         help="Store path (default: $BETB2B_DB_PATH / DATABASE_URL if set)")

        # compare-match
        cm = sub.add_parser("compare-match", help="Compare match page UI data vs API endpoints")
        cm.add_argument("--skin", "-s", default=_env("BETB2B_SKIN", "linebet"), help="Skin name (default: linebet)")
        cm.add_argument("--sport", default=_env("BETB2B_SPORT", "basketball"),
                        help="Sport slug (basketball, football, etc.)")
        cm.add_argument("--event-id", default=None,
                        help="Target event ID (numeric). Auto-discovers if not set.")
        cm.add_argument("--match-url", default=None,
                        help="Explicit match page URL (overrides auto-construction)")
        cm.add_argument("--live", action="store_true",
                        help="Use live path instead of prematch (line)")
        cm.add_argument("--settle", type=float, default=12.0,
                        help="SPA settle seconds (default: 12)")
        cm.add_argument("--output", default=None,
                        help="Output directory for report + artifacts")
        cm.add_argument("--headless", action="store_true", default=True,
                        help="Headless browser (default: True)")
        cm.add_argument("--hover", action="store_true", default=True,
                        help="Hover team names to trigger H2H popups")

        return parser

    def create_parser(self) -> argparse.ArgumentParser:
        """Return the argument parser (for the ``src.main`` dispatcher, which
        parses argv itself then calls :meth:`run_args`)."""
        return self.parser

    async def run(self, argv: Optional[List[str]] = None) -> int:
        """Parse ``argv`` and dispatch. Used by the standalone entry point
        (``python -m src.sites.betb2b.cli``)."""
        args = self.parser.parse_args(argv)
        return await self.run_args(args)

    async def run_args(self, args: argparse.Namespace) -> int:
        """Dispatch already-parsed args. Used by the ``src.main`` dispatcher
        (which calls ``create_parser().parse_args()`` before ``run_args``)."""
        self._configure_logging(verbose=args.verbose, quiet=args.quiet)

        if args.command == "scrape":
            return await self._cmd_scrape(args)
        if args.command == "poll":
            return await self._cmd_poll(args)
        if args.command == "info":
            return self._cmd_info(args)
        if args.command == "skins":
            return self._cmd_skins(args)
        if args.command == "sports":
            return self._cmd_sports(args)
        if args.command == "probe":
            return await self._cmd_probe(args)
        if args.command == "schedule":
            return await self._cmd_schedule(args)
        if args.command == "results":
            return await self._cmd_results(args)
        if args.command == "quota":
            return await self._cmd_quota(args)
        if args.command == "drain-outbox":
            return self._cmd_drain_outbox(args)
        if args.command == "repair-data":
            return self._cmd_repair_data(args)
        if args.command == "reset":
            return self._cmd_reset(args)
        if args.command == "view":
            return self._cmd_view(args)
        if args.command == "compare-match":
            return await self._cmd_compare_match(args)

        self.parser.print_help()
        return 2

    # ------------------------------------------------------------------ #
    async def _scrape_one(self, skin_name, args, proxy_manager, proxy_endpoint_id):
        """Scrape one skin and (if --db) persist it. Returns the result dict."""
        from src.sites.betb2b import BetB2BScraper

        skin = _load_skin(skin_name)
        if getattr(args, "no_subgames", False):
            skin = skin.with_overrides(features={**skin.features, "subgames": False})
        elif getattr(args, "subgames", False):
            skin = skin.with_overrides(features={**skin.features, "subgames": True})
        no_db = getattr(args, "no_db", False)
        failed_ids: list = []
        db_target = getattr(args, "db", None) or db_path()
        id_filter = None
        skip = None if getattr(args, "refetch", False) else getattr(args, "skip_processed", None)
        if skip is not None and not no_db:
            from src.sites.betb2b.store import unprocessed_ids

            def id_filter(pairs, _t=db_target, _w=float(skip), _s=skin_name):
                return unprocessed_ids(pairs, _t, refresh_window=_w, skin=_s)

        async with BetB2BScraper(
            skin, proxy_manager=proxy_manager, proxy_endpoint_id=proxy_endpoint_id,
            rate_limit_per_minute=args.rate, settle_seconds=args.settle,
            sport=args.sport, direct=getattr(args, "direct", False) or None,
            id_filter=id_filter,
            probe_filter=(None if no_db else
                          (lambda ds, ids, _t=db_target: store_probe_state(ids, _t, ds))),
        ) as scraper:
            result = await scraper.scrape(
                action=args.action, sport_id=args.sport_id,
                count=args.count, timeout_seconds=args.timeout,
            )
            if not no_db and not getattr(args, "no_results", False):
                await _update_results(scraper, db_target, skin_name)
                try:
                    await _backfill_stat_ids(scraper, db_target, skin_name)
                except Exception as exc:  # noqa: BLE001 — best-effort
                    print(f"  [{skin_name}] WARNING: stat id backfill failed: {exc}", file=sys.stderr)
                if skin.features.get("h2h", True):
                    try:
                        await _backfill_h2h(scraper, db_target, skin_name)
                    except Exception as exc:  # noqa: BLE001 — best-effort
                        print(f"  [{skin_name}] WARNING: h2h backfill failed: {exc}", file=sys.stderr)
            failed_ids = list((getattr(scraper, "last_fetch_stats", None) or {}).get("failed_ids", []))

        if result.get("error"):
            print(f"  [{skin_name}] FAILED: {result['error']}", file=sys.stderr)
        if not no_db:
            try:
                from src.sites.betb2b.store import persist_result

                run_id = persist_result(result, db_target)
                print(
                    f"  [{skin_name}] persisted run {run_id} "
                    f"({result.get('event_count', 0)} events) → {_describe_store(db_target)}",
                    file=sys.stderr,
                )
            except Exception as exc:  # noqa: BLE001
                print(f"  [{skin_name}] WARNING: --db persist failed: {exc}", file=sys.stderr)

        if failed_ids:
            fb = [x.strip() for x in (getattr(args, "fallback_skins", "") or "").split(",") if x.strip()]
            await _fallback_fetch(failed_ids, [x for x in fb if x != skin_name], args,
                                  None if no_db else db_target, skin_name)

        # Opt-in ingest to the scorewise-engine (one PredictRequest per scope).
        ingest = getattr(args, "ingest", None)
        if ingest:
            url = os.environ.get("SCOREWISE_ENGINE_URL") if ingest == "env" else ingest
            if not url:
                print(f"  [{skin_name}] ingest skipped: no engine URL "
                      "(--ingest URL or $SCOREWISE_ENGINE_URL)", file=sys.stderr)
            else:
                try:
                    from src.sites.betb2b.export.scorewise import (
                        build_ingest_matches, post_ingest,
                    )
                    matches = build_ingest_matches(result.get("events") or [])
                    if not skin.features.get("subgames", True):
                        print(f"  [{skin_name}] note: only FULL_MATCH and the two team "
                              "totals are being ingested — the half and quarter scopes "
                              "need their own totals line, which comes from --subgames.",
                              file=sys.stderr)
                    summ = await post_ingest(
                        matches, url, token=os.environ.get("SCOREWISE_API_KEY") or os.environ.get("SCOREWISE_TOKEN"),
                        scraped_at=result.get("extracted_at"),
                    )
                    print(f"  [{skin_name}] ingest → {len(matches)} matches: {summ}",
                          file=sys.stderr)
                except Exception as exc:  # noqa: BLE001
                    print(f"  [{skin_name}] WARNING: ingest failed: {exc}", file=sys.stderr)
        return result

    async def _cmd_scrape(self, args: argparse.Namespace) -> int:
        # Reconcile the easy positional form (`scrape linebet live`) with the
        # --skin/--action flags. Positionals win when given.
        try:
            skin_token, args.action = _reconcile_scrape_target(
                getattr(args, "skin_pos", None), getattr(args, "status_pos", None),
                args.skin, args.action,
            )
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

        skins = _resolve_skins(skin_token, all_skins=getattr(args, "all_skins", False))
        pm_and_id = _build_proxy_manager_from_env()
        proxy_manager = pm_and_id[0] if pm_and_id else None
        proxy_endpoint_id = pm_and_id[1] if pm_and_id else None

        if args.no_live:
            print(json.dumps({
                "skins": skins, "action": args.action, "sport": args.sport,
                "count": args.count, "would_run": True,
                "note": "--no-live set; skipping the live scrape.",
            }, indent=2))
            return 0

        # One skin: keep the classic single-result JSON on stdout.
        if len(skins) == 1:
            try:
                result = await self._scrape_one(
                    skins[0], args, proxy_manager, proxy_endpoint_id)
            except Exception as exc:  # noqa: BLE001
                print(f"ERROR: scrape failed: {exc}", file=sys.stderr)
                return 1
            return self._emit(result, args, summary=True)

        # Multiple skins: scrape each (sequentially — one tunnel), persist to the
        # shared --db, emit a combined summary. This is the cross-skin
        # collection path — all skins land in one store keyed by event_id.
        print(f"Scraping {len(skins)} skins: {', '.join(skins)} "
              f"(action={args.action})", file=sys.stderr)
        results = []
        for name in skins:
            try:
                results.append(await self._scrape_one(
                    name, args, proxy_manager, proxy_endpoint_id))
            except Exception as exc:  # noqa: BLE001
                print(f"  [{name}] ERROR: {exc}", file=sys.stderr)
                results.append({"skin": name, "error": str(exc), "event_count": 0})
        combined = {
            "skins": skins, "action": args.action,
            "results": results,
            "total_events": sum(r.get("event_count", 0) for r in results),
        }
        return self._emit(combined, args, summary=True)

    # ------------------------------------------------------------------ #
    async def _cmd_schedule(self, args: argparse.Namespace) -> int:
        from src.sites.betb2b.scheduler import BetB2BScheduler

        db = args.db if args.db else None  # "" (bare --db) or None → scheduler default
        sched = BetB2BScheduler(
            args.skin, sport=args.sport, db_path=db, direct=not args.no_direct,
            scheduled_interval=args.scheduled_interval, live_interval=args.live_interval,
            refresh_window=args.refresh_window, results_interval=args.results_interval,
            quota_interval=args.quota_interval,
        )
        print(f"scheduler: skin={args.skin} sport={args.sport} "
              f"scheduled={args.scheduled_interval:.0f}s live={args.live_interval:.0f}s "
              f"quota={args.quota_interval:.0f}s "
              f"(SIGTERM/Ctrl-C to stop)", file=sys.stderr)
        # As a Railway worker this runs forever until the platform sends
        # SIGTERM on redeploy/shutdown. Handle it (and SIGINT) gracefully → stop()
        # lets the current pass finish and run()'s finally closes the scraper, so
        # no half-written persist. add_signal_handler is unavailable on some
        # platforms (Windows) — the KeyboardInterrupt/CancelledError except covers those.
        import signal
        try:
            loop = asyncio.get_running_loop()
            for _sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    loop.add_signal_handler(_sig, sched.stop)
                except (NotImplementedError, RuntimeError):
                    pass
        except RuntimeError:
            pass
        try:
            await sched.run()
        except (KeyboardInterrupt, asyncio.CancelledError):
            sched.stop()
        print("scheduler stopped", file=sys.stderr)
        return 0

    # ------------------------------------------------------------------ #
    def _cmd_reset(self, args: argparse.Namespace) -> int:
        """Delete stored data: a dry run showing the target and row counts unless --force."""
        from src.sites.betb2b import store

        if args.local:
            os.environ["BETB2B_STORE_MODE"] = "local"
        db = args.db or db_path()
        targets = [("remote/primary" if os.environ.get("DATABASE_URL") and not args.local else "local", db)]
        if args.also_local and os.environ.get("DATABASE_URL") and not args.local:
            targets.append(("local copy + replay queue", db))
        rc = 0
        for label, path in targets:
            local_only = label.startswith("local")
            if local_only and len(targets) > 1:
                conn = store._connect_sqlite(path)            # the local file, bypassing DATABASE_URL
            else:
                conn = store.init_db(path)
            try:
                print(f"{label}: {_describe_store(path) if not local_only or len(targets) == 1 else path}",
                      file=sys.stderr)
                before = store.counts(conn)
                print("  rows now: " + (", ".join(f"{k}={v}" for k, v in before.items() if v) or "none"),
                      file=sys.stderr)
                if not args.force:
                    print("  dry run — nothing deleted. Re-run with --force to delete "
                          f"(scope={args.scope}).", file=sys.stderr)
                    continue
                if args.scope == "facts":
                    store.truncate_facts(conn)
                else:
                    store.reset_all(conn)
                after = store.counts(conn)
                print("  deleted. rows now: " + (", ".join(f"{k}={v}" for k, v in after.items() if v) or "none"),
                      file=sys.stderr)
            except Exception as exc:  # noqa: BLE001
                print(f"  reset failed: {exc}", file=sys.stderr)
                rc = 1
            finally:
                conn.close()
        return rc

    def _cmd_drain_outbox(self, args: argparse.Namespace) -> int:
        """Explicitly replay the local fallback outbox into the primary.

        Closes the cross-process gap (B-2026-10-03-5): the automatic drain only
        runs inside a process still in fallback mode, so rows a short-lived
        launchd job queued during an outage sit on disk until this is run.
        """
        from src.sites.betb2b import store_fallback

        # bare --db or omitted → the module's own resolution
        # ($BETB2B_FALLBACK_DB_PATH > the store path > the service default).
        explicit = None if args.db in (None, "") else args.db
        out = store_fallback.drain_outbox(explicit)

        print(f"fallback store : {out.get('path')}")
        print(f"queued         : {out['queued']}")
        print(f"drained        : {out['drained']}")
        print(f"remaining      : {out['remaining']}")
        print(f"status         : {out['status']}")
        note = {
            "empty": "outbox empty — nothing to drain",
            "disabled": "BETB2B_FALLBACK=0 — the fallback store is off",
            "no_primary": "no DATABASE_URL — no primary to replay into",
            "primary_unwritable": "primary not writable now — outbox left queued; "
                                  "re-run once it recovers",
            "drained": "outbox fully replayed to the primary",
            "partial": "outbox partially replayed — re-run to continue",
            "primary_broke": "primary failed mid-drain — the rest stay queued; "
                             "re-run once it recovers",
        }.get(out["status"], "")
        if note:
            print(f"note           : {note}")
        # Non-zero only when rows we meant to drain are still stranded, so a boot
        # step / monitor can alert on it.
        return 0 if out["remaining"] == 0 else 1

    def _cmd_repair_data(self, args: argparse.Namespace) -> int:
        """Clean already-stored rows (see ``store.repair_data_quality``)."""
        from src.sites.betb2b import store

        db = args.db
        if db == "" or db is None:
            from src.sites.betb2b.service import db_path
            db = db_path()
        conn = store.init_db(db)
        try:
            out = store.repair_data_quality(conn)
        finally:
            conn.close()
        for name, n in out.items():
            print(f"{name:32s}: {n}")
        return 0

    async def _cmd_results(self, args: argparse.Namespace) -> int:
        """On-demand results: no odds scrape, no pages — only the statisticfeed result lookups.

        ``--event ID`` (repeatable) asks for exactly those stored matches, whatever their age.
        ``--auto`` asks for every stored match that is due (started 2.5 h+ ago, no result yet),
        uncapped, and also fills their period scores and statistics. Always direct mode
        (data fetching only), so it is allowed on a geo-restricted machine."""
        from src.sites.betb2b import BetB2BScraper, store

        if not (args.event or args.auto or args.live or args.set or args.give_up):
            print("results: give --auto (every due match), --live (capture live scores + promote "
                  "finished minor-league games), --event ID (that match only), "
                  "--set ID=HOME-AWAY or --give-up ID", file=sys.stderr)
            return 2
        skin_name = args.skin_pos or args.skin
        db_target = args.db or db_path()
        if args.set or args.give_up:
            rc = self._manual_results(store, db_target, skin_name, args.set, args.give_up)
            if rc or not (args.event or args.auto or args.live):
                return rc
        skin = _load_skin(skin_name)
        async with BetB2BScraper(skin, sport=args.sport, direct=True) as scraper:
            if args.event:
                conn = store.init_db(db_target)
                try:
                    found = store.events_by_ids(conn, args.event)
                finally:
                    conn.close()
                known = {e for e, _, _ in found}
                for eid in args.event:
                    if str(eid) not in known:
                        print(f"  [{skin_name}] {eid}: not in the store — scrape it first",
                              file=sys.stderr)
                todo = [(e, sid) for e, sid, st in found if st != 3]
                for e, _, st in found:
                    if st == 3:
                        print(f"  [{skin_name}] {e}: result already stored", file=sys.stderr)
                await _record_pending_results(scraper, db_target, skin_name, todo)
            if args.auto:
                await _update_results(scraper, db_target, skin_name, limit=args.limit)
            if args.live:
                await _capture_live_results(scraper, db_target, skin_name)
        return 0

    @staticmethod
    def _manual_results(store, db_target: str, skin_name: str, sets, give_ups) -> int:
        """``results --set ID=H-A`` / ``--give-up ID``: results typed in by a person for matches the
        source does not cover. Only stored, not-yet-finished matches; nothing is overwritten."""
        import re
        scores = {}
        for item in sets:
            m = re.fullmatch(r"\s*(\w+)\s*=\s*(\d+)\s*[-:]\s*(\d+)\s*", item)
            if not m:
                print(f"results: --set {item!r}: expected ID=HOME-AWAY, e.g. 758494093=62-64", file=sys.stderr)
                return 2
            scores[m.group(1)] = (int(m.group(2)), int(m.group(3)))
        at = datetime.now(timezone.utc).isoformat()
        conn = store.init_db(db_target)
        try:
            rid = store.begin_backfill_run(conn, skin_name, "results_manual", at=at)
            known = {e: st for e, _, st in store.events_by_ids(conn, list(scores) + list(give_ups))}
            for eid, (h, a) in scores.items():
                if eid not in known:
                    print(f"  [{skin_name}] {eid}: not in the store", file=sys.stderr)
                elif known[eid] == 3:
                    print(f"  [{skin_name}] {eid}: already has a result — left alone", file=sys.stderr)
                else:
                    store.record_result(conn, eid, score_home=h, score_away=a,
                                        winner=1 if h > a else 2 if a > h else 0, status=3, at=at)
                    store.record_coverage(conn, rid, eid, skin_name, "result_manual", "offered", at=at)
                    print(f"  [{skin_name}] {eid}: set {h}-{a} (manual)", file=sys.stderr)
            for eid in give_ups:
                if eid not in known:
                    print(f"  [{skin_name}] {eid}: not in the store", file=sys.stderr)
                elif known[eid] is not None:
                    print(f"  [{skin_name}] {eid}: already resolved — left alone", file=sys.stderr)
                else:
                    store.give_up_event(conn, rid, eid, skin_name, at=at)
                    print(f"  [{skin_name}] {eid}: closed out, no result at the source", file=sys.stderr)
        finally:
            conn.close()
        return 0

    async def _cmd_quota(self, args: argparse.Namespace) -> int:
        """One-shot hosted-store size check; optional bounded prune."""
        from src.sites.betb2b import quota, store

        prune_days = args.prune_days if args.prune_days is not None else quota.prune_days()
        prune_batch = args.prune_batch if args.prune_batch is not None else quota.prune_batch()

        db = args.db  # "" (bare --db) → service default; None → store default resolution
        if db == "" or db is None:
            from src.sites.betb2b.service import db_path
            db = db_path()
        conn = store.init_db(db)
        try:
            used = store.db_bytes(conn)
            st = quota.evaluate(used, limit=args.limit_mb,
                                warn=args.warn_pct, critical=args.critical_pct)
            if st is None:
                print("quota: store size unavailable", file=sys.stderr)
                return 1
            counts = store.prune_counts(conn, days=prune_days)
        finally:
            conn.close()

        print(f"store size : {st['used_mb']:.1f} MB")
        print(f"limit      : {st['limit_mb']:.0f} MB  ({st['pct']:.0f}% used)")
        over_note = " — OVER: the provider likely flipped the store read-only" if st["over"] else ""
        print(f"level      : {st['level'].upper()}{over_note}")
        print(f"prunable   : {counts}  (events older than {prune_days:g} day(s))")
        if st["level"] == "ok" and not ((args.prune and args.force) or args.truncate_facts):
            print("no prune needed at this level")
            return 0
        if args.truncate_facts and not args.force:
            print("--truncate-facts is destructive (all fact/run history) — "
                  "add --force to confirm")
            return 2
        if args.truncate_facts:
            conn = store.init_db(db)
            try:
                out = store.truncate_facts(conn)
            finally:
                conn.close()
            print(f"truncated  : {', '.join(out['tables'])}")
            print("kept       : events (results/grades), sports, countries, "
                  "leagues, teams, markets")
            print("note       : space reclaims immediately (no vacuum needed)")
            return 0
        if not args.prune:
            print("dry run — re-run with --prune to delete the prunable fact rows "
                  "(--force to prune even below the critical level)")
            return 0

        conn = store.init_db(db)
        try:
            deleted = store.prune_expired(conn, days=prune_days, batch=prune_batch)
        finally:
            conn.close()
        total = sum(v for k, v in deleted.items() if k != "events_pruned")
        print(f"pruned     : {total} row(s) across {deleted.get('events_pruned', 0)} event(s) {deleted}")
        print("note: freed pages are reused by new writes; the provider's "
              "reported size shrinks after its vacuum cycle")
        return 0

    # ------------------------------------------------------------------ #
    async def _cmd_poll(self, args: argparse.Namespace) -> int:
        # Same friendly grammar as scrape (skin may be a comma-list / --all-skins).
        try:
            skin_token, args.action = _reconcile_scrape_target(
                getattr(args, "skin_pos", None), getattr(args, "status_pos", None),
                args.skin, args.action,
            )
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

        skins = _resolve_skins(skin_token, all_skins=getattr(args, "all_skins", False))
        pm_and_id = _build_proxy_manager_from_env()
        proxy_manager = pm_and_id[0] if pm_and_id else None
        proxy_endpoint_id = pm_and_id[1] if pm_and_id else None

        from src.sites.betb2b.poll import poll_loop
        from src.sites.betb2b.store import counts, init_db

        conn = init_db(args.db)

        # One cycle = scrape + persist EVERY skin (into the one shared store).
        async def _scrape_once() -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            for name in skins:
                try:
                    out.append(await self._scrape_one(
                        name, args, proxy_manager, proxy_endpoint_id))
                except Exception as exc:  # noqa: BLE001
                    print(f"  [{name}] ERROR: {exc}", file=sys.stderr, flush=True)
                    out.append({"skin": name, "event_count": 0, "error": str(exc)})
            return out

        def _on_cycle(n: int, results: List[Dict[str, Any]], _: Any) -> None:
            c = counts(conn)
            ev = sum(r.get("event_count", 0) for r in results)
            print(
                f"[cycle {n}] {len(skins)} skin(s), {ev} events | store: "
                f"{c['events']} events, {c['odds_snapshots']} odds rows",
                file=sys.stderr, flush=True,
            )

        def _on_error(n: int, exc: Exception) -> None:
            print(f"[cycle {n}] ERROR: {exc}", file=sys.stderr, flush=True)

        print(
            f"Polling {len(skins)} skin(s) [{', '.join(skins)}] action={args.action} "
            f"every {args.interval:.0f}s → {args.db}  (Ctrl-C to stop)",
            file=sys.stderr, flush=True,
        )
        try:
            done = await poll_loop(
                scrape_once=_scrape_once,
                persist=lambda _results: None,  # persistence happens per-skin in _scrape_one
                interval=args.interval, cycles=args.cycles,
                max_seconds=args.for_seconds,
                on_cycle=_on_cycle, on_error=_on_error,
            )
            print(f"Poll finished: {done} cycle(s). Store: {args.db}", file=sys.stderr)
            return 0
        except KeyboardInterrupt:
            print("\nPoll interrupted — stopping cleanly.", file=sys.stderr)
            return 0
        finally:
            conn.close()

    def _cmd_info(self, args: argparse.Namespace) -> int:
        skin = _load_skin(args.skin)
        from src.sites.betb2b import BetB2BScraper
        # Instantiate the scraper just to read the resolved sport context.
        scraper = BetB2BScraper(skin, sport=getattr(args, "sport", None))
        info: Dict[str, Any] = {
            "skin": skin.to_dict(),
            "actions": sorted(_VALID_ACTIONS),
            "extraction_mode": "hybrid",
            "sport": scraper.sport_scraper.to_dict(),
            "sport_context": scraper.sport_ctx.to_dict(),
            "feed_urls": {
                "live_events_top": skin.feed_url("events_top", root="live"),
                "line_events_top": skin.feed_url("events_top", root="line"),
                "sports_short": skin.feed_url("sports_short", root="line"),
                "top_champs": skin.feed_url("top_champs", root="line"),
            },
            "bootstrap_urls": {
                "home": skin.bootstrap_url("home"),
                "live": skin.bootstrap_url("live"),
                "sport_line": (
                    f"{skin.base_url}{scraper.sport_ctx.bootstrap_path}"
                    if scraper.sport_ctx.slug else None
                ),
                "sport_live": (
                    f"{skin.base_url}{scraper.sport_ctx.live_bootstrap_path}"
                    if scraper.sport_ctx.slug else None
                ),
            },
            "validation_errors": skin.validate(),
        }
        return self._emit(info, args, always_pretty=True)

    def _cmd_skins(self, args: argparse.Namespace) -> int:
        skins = _list_skins()
        out = {"skins": skins, "count": len(skins), "skins_dir": str(_skins_dir())}
        return self._emit(out, args, always_pretty=True)

    def _cmd_sports(self, args: argparse.Namespace) -> int:
        from src.sites.betb2b.sports import list_sport_scraper_summaries

        summaries = list_sport_scraper_summaries()
        if getattr(args, "verbose", False):
            out: Dict[str, Any] = {
                "sports": [
                    {**s, "_full_config": (
                        # Re-instantiate to dump the full config (selectors, overrides).
                        # This is verbose but valuable for debugging selector drift.
                        __import__(
                            "src.sites.betb2b.sports", fromlist=["get_sport_scraper"]
                        ).get_sport_scraper(slug=s["slug"]).to_dict()
                    )}
                    for s in summaries
                ],
                "count": len(summaries),
            }
        else:
            out = {"sports": summaries, "count": len(summaries)}
        return self._emit(out, args, always_pretty=True)

    async def _cmd_probe(self, args: argparse.Namespace) -> int:
        skin = _load_skin(args.skin)
        pm_and_id = _build_proxy_manager_from_env()
        proxy_manager = pm_and_id[0] if pm_and_id else None
        proxy_endpoint_id = pm_and_id[1] if pm_and_id else None

        from src.sites.betb2b import BetB2BScraper

        try:
            async with BetB2BScraper(
                skin,
                proxy_manager=proxy_manager,
                proxy_endpoint_id=proxy_endpoint_id,
                settle_seconds=args.settle,
                sport=getattr(args, "sport", None),
            ) as scraper:
                # Bootstrap the session explicitly — proves the proxy +
                # cookie harvest path end-to-end without polling feeds.
                session = await scraper.session_manager.get_session()
                info = scraper.get_info()
                probe_result = {
                    "skin": skin.name,
                    "domain": skin.domain,
                    "sport": scraper.sport_scraper.slug or "all",
                    "sport_id": scraper.sport_scraper.sport_id,
                    # Only "harvested" if cookies actually came back: a challenged or
                    # empty bootstrap used to be reported as a success with 0 cookies.
                    "session_harvested": len(session.cookies) > 0,
                    "cookie_count": len(session.cookies),
                    "security": _guard_state(scraper.session_manager.guard),
                    "session_age_seconds": (
                        scraper.session_manager.session_age.total_seconds()
                        if scraper.session_manager.session_age else None
                    ),
                    "user_agent": (session.user_agent or "")[:80],
                    "proxy": info["proxy_endpoint"],
                    "would_call": {
                        "live_events_top": skin.feed_url("events_top", root="live"),
                        "line_events_top": skin.feed_url("events_top", root="line"),
                        "sport_bootstrap_path": scraper.sport_ctx.bootstrap_path,
                    },
                }
        except Exception as exc:  # noqa: BLE001
            probe_result = {
                "skin": skin.name,
                "domain": skin.domain,
                "session_harvested": False,
                "error": str(exc),
            }
            guard = getattr(locals().get("scraper"), "session_manager", None)
            if guard is not None:
                probe_result["security"] = _guard_state(guard.guard)
            print(json.dumps(probe_result, indent=2), file=sys.stderr)
            return 1

        if args.output:
            Path(args.output).write_text(json.dumps(probe_result, indent=2), encoding="utf-8")
            print(f"Wrote probe result to {args.output}", file=sys.stderr)
        else:
            print(json.dumps(probe_result, indent=2))
        return 0

    def _cmd_view(self, args: argparse.Namespace) -> int:
        from src.sites.betb2b.storage import decompress_file, load_json

        path = Path(args.path)
        if not path.exists():
            print(f"ERROR: no such file: {path}", file=sys.stderr)
            return 1

        if args.decompress_to:
            out = decompress_file(path, args.decompress_to)
            print(f"Decompressed {path} -> {out}", file=sys.stderr)
            return 0

        try:
            payload = load_json(path)
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR: could not read {path}: {exc}", file=sys.stderr)
            return 1
        indent = None if args.compact else 2
        print(json.dumps(payload, indent=indent, default=str, ensure_ascii=False))
        return 0

    async def _cmd_compare_match(self, args: argparse.Namespace) -> int:
        from src.sites.betb2b.scripts.compare_match import main as compare_main

        # Reconstruct sys.argv for the script's own parser.
        script_argv = [
            "--skin", args.skin,
            "--sport", args.sport,
            "--settle", str(args.settle),
        ]
        if args.event_id:
            script_argv += ["--event-id", args.event_id]
        if args.match_url:
            script_argv += ["--match-url", args.match_url]
        if args.live:
            script_argv.append("--live")
        if args.output:
            script_argv += ["--output", args.output]
        if args.hover:
            script_argv.append("--hover")
        if getattr(args, "verbose", False):
            script_argv.append("--verbose")

        import sys as _sys
        old_argv = _sys.argv
        try:
            _sys.argv = ["compare-match"] + script_argv
            return await compare_main()
        finally:
            _sys.argv = old_argv

    # ------------------------------------------------------------------ #
    @staticmethod
    def _summarize_result(r: Dict[str, Any]) -> str:
        """A few readable lines for one scrape result (instead of its full JSON)."""
        events = r.get("events") or []
        markets = sum(len(e.get("markets") or []) for e in events)
        h2h = sum(1 for e in events if (e.get("h2h_data") or {}).get("game_shorts"))
        cov: Dict[str, int] = {}
        for e in events:
            for c in e.get("coverage") or []:
                if c.get("dataset") == "totals":
                    cov[c.get("status")] = cov.get(c.get("status"), 0) + 1
        line = (f"{r.get('skin')} {r.get('action')}: {'ok' if r.get('success', r.get('error') is None) else 'FAILED'}"
                f" — {len(events)} events, {markets} markets, {h2h} with H2H"
                f" in {float(r.get('scrape_duration_seconds') or 0):.0f}s")
        if cov:
            line += "\n  totals lines: " + ", ".join(f"{k} {v}" for k, v in sorted(cov.items()))
        if r.get("error"):
            line += f"\n  error: {r['error']}"
        return line

    def _emit(self, payload: Dict[str, Any], args: argparse.Namespace, always_pretty: bool = False,
              summary: bool = False) -> int:
        indent = 2 if (getattr(args, "pretty", False) or always_pretty) else None
        output = getattr(args, "output", None)
        if output:
            from src.sites.betb2b.storage import dump_json

            # --compress forces gzip; otherwise auto (large results compress anyway).
            compress = True if getattr(args, "compress", False) else None
            written = dump_json(payload, output, compress=compress, indent=indent)
            size = written.stat().st_size
            note = " (gzip)" if written.suffix == ".gz" else ""
            print(f"Wrote {size} bytes to {written}{note}", file=sys.stderr)
        elif summary and not getattr(args, "json", False):
            # A summary, not hundreds of events of JSON; the data is in the store.
            # `--json` prints the full result, `--output FILE` writes it.
            results = payload.get("results") if "results" in payload else [payload]
            for r in results:
                print(self._summarize_result(r))
            print("(full JSON: add --json or --output FILE)", file=sys.stderr)
        else:
            print(json.dumps(payload, indent=indent, default=str))
        return 0

    def _configure_logging(self, verbose: bool, quiet: bool) -> None:
        if quiet:
            level = logging.ERROR
        elif verbose:
            level = logging.DEBUG
        else:
            level = logging.INFO
        logging.basicConfig(
            level=level,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            stream=sys.stderr,
        )


class BetB2BMainCLI:
    """Adapter that exposes :class:`BetB2BCLI` through the ``src.main``
    dispatcher contract (``create_parser()`` + ``run(args, interrupt_handler=,
    shutdown_coordinator=)``), so betb2b runs via
    ``python -m src.main betb2b …`` alongside the other sites.

    betb2b's own flags are unchanged — only the invocation path differs.
    The interrupt/shutdown kwargs are accepted for signature compatibility;
    the scraper manages its own async lifecycle via ``async with``.
    """

    def __init__(self) -> None:
        self._cli = BetB2BCLI()

    def create_parser(self) -> argparse.ArgumentParser:
        return self._cli.create_parser()

    async def run(
        self,
        args: argparse.Namespace,
        interrupt_handler: Any = None,
        shutdown_coordinator: Any = None,
    ) -> int:
        return await self._cli.run_args(args)

# `python -m src.sites.betb2b.cli.main <cmd>` is the form documented in
# AGENTS.md. Without this guard it imports and exits 0 in silence — the
# package entry point lives in `cli/__main__.py`, which runs the same CLI.
if __name__ == "__main__":
    sys.exit(asyncio.run(BetB2BCLI().run()))
