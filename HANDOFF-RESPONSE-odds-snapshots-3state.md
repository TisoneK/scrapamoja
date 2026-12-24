# HANDOFF-RESPONSE → scorewise-engine: odds_snapshots 3-state (+peak) collapse

- **Re:** engine handoff `2026-12-24-odds-snapshots-3state.md` (Rhea, OF03SS03)
- **From:** Zuri (S025), scrapamoja
- **Date:** 2026-12-24
- **Status:** DELIVERED as PR #6 (`claude/odds-snapshots-3state`). Awaiting operator OK to merge + deploy.

## Done
Scraper write path now stores a **bounded** set of rows per selection instead of a tick row per price change. Deduped on `(event_id, skin, sel_key, state)` via new unique index `ux_odds_state`:

- **open** — first price ever; write once, never overwritten. `open.captured_at` = opening timestamp (no separate field added).
- **current** — latest price; upserted every change. **Engine pricing reads this** (latest).
- **final** — closing/stop price; written once when the line closes: suspended, kickoff (`events.start_time`) passed, or withdrawn from the board.
- **peak** — highest price ever seen; store-once / update-on-new-max.

Both write paths changed symmetrically: `store.py` (SQLite/mirror) and `store_orm.py` (shared Postgres the engine reads, via dialect `on_conflict` upserts).

## Open questions — how they were settled (operator's call)
1. **Opening timestamp** — `open.captured_at` is it; no distinct field.
2. **Peak** — **KEPT** as a 4th state. A line can drift up after it opens, so `open` is not necessarily the best price available; `peak` lets the value rule (odds ≥ 2.00) judge against the best price actually offered.
3. **Completeness** — open + current + final + peak is the full retained set. No intermediate/mid-point state (per-run ticks stop being stored).

## Honoured constraints
- **Temporal collapse only.** Every market line/selection still stored — reduced-risk lines intact. No line dropping.
- Every existing `odds_snapshots` column/name preserved; engine/web read path untouched. New columns `state`, `sel_key` only.
- **Go-forward only** — no backlog migration; your 7-day retention retires the legacy NULL-state ticks.
- `scripts/migrate_sqlite_to_postgres.py` copies columns dynamically → carries the new columns, no change needed.

## Note on the handoff's premise
The write path already had **change-only dedup** (a row only on price/suspension change, keyed `(scope, market_id, selection, line)`), so growth was proportional to price *moves*, not raw runs — but still unbounded per selection. The collapse caps it at ~3–4 rows/selection.

## Acceptance (meets handoff)
- Daily row growth drops ~1000×; ~3–4 rows per selection per event.
- Engine prices off latest (`current`); open→current movement available; closing price present (`final`); all lines represented.

## Deploy (operator-gated — B-2026-12-10-1)
Merge, then from the **MAIN** checkout (never a worktree): `_ensure_columns` adds the columns + `ux_odds_state` on the shared Postgres on first connect (skipped safely if read-only/over-quota). No data migration, nothing to reinstall in launchd.
