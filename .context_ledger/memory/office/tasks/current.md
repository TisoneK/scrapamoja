# Current Task (overwrite each session)

Holds exactly one task — the one being worked on right now. Set it at
session start (protocol Step 3), clear it at session end (Step 15). If
you find a stale in-progress entry here, a prior session died mid-task —
its roster row (if left behind) says who was here; check the session
entry and backlog before starting.

- **Session:** Zuri (S025)
- **Task:** Engine handoff `2026-12-24-odds-snapshots-3state` — collapse append-only `odds_snapshots` (grew to ~16 GB/72M rows, crashed local Postgres 2026-12-22) to bounded states per selection at the scraper write path.
- **Status:** BUILT + PUSHED as **PR #6** (`claude/odds-snapshots-3state`). Full gate green. Awaiting operator OK to MERGE + DEPLOY.
  - SHIPPED: per selection keep rows deduped on `(event_id, skin, sel_key, state)` via new unique index `ux_odds_state` — `open` (first price, write-once), `current` (latest, upsert/change), `final` (closing price, write-once on close = suspended | kickoff passed | withdrawn), `peak` (max price, store-once/update-on-new-max). Both write paths: `store.py` (SQLite/mirror) + `store_orm.py` (shared Postgres, dialect `on_conflict` upserts). New cols `state`,`sel_key` added idempotently (`_ADDED_COLUMNS`/`_ADDED_COLUMNS_PG` + index in `_ensure_columns`, read-only-DB tolerant). Reads (`latest_odds`,`_last_odds`,`cross_skin_odds`) scoped to `current`/legacy so `MAX(snap_id)` still resolves latest. `line_movement` now returns the retained states. Go-forward only; legacy NULL-state ticks retired by existing 7d retention. `migrate_sqlite_to_postgres.py` copies cols dynamically → no change.
  - OPERATOR DECISIONS (open Qs in handoff): peak=KEEP (4th state); apply EVERYWHERE (both backends); opening ts = `open.captured_at` (no extra field); no intermediate state.
  - CONSTRAINT honoured: temporal collapse only — every line/selection still stored (reduced-risk lines intact); existing cols/names untouched (engine/web read path unchanged).
  - VERIFIED: new tests both backends (peak-after-drift, final on suspend/kickoff/withdraw, per-selection bound) + existing tick-count tests updated to bounded-state model; full pre-commit gate green. Response doc `HANDOFF-RESPONSE-odds-snapshots-3state.md` on the PR branch.
  - DEPLOY (operator): merge, then from the **MAIN** checkout the cols+`ux_odds_state` auto-add on first Postgres connect (B-2026-12-10-1 — never the worktree). No data migration, nothing to reinstall in launchd.
