# Current Task (overwrite each session)

Holds exactly one task — the one being worked on right now. Set it at
session start (protocol Step 3), clear it at session end (Step 15). If
you find a stale in-progress entry here, a prior session died mid-task —
its roster row (if left behind) says who was here; check the session
entry and backlog before starting.

- **Session:** _none — idle._
- **Task:** _none in progress._
- **Status:** Last closed: Zuri (S025) delivered + DEPLOYED engine handoff `2026-12-24-odds-snapshots-3state` — odds_snapshots bounded-state collapse, merged to main (PR #6, merge `1a0bcd1`). Postgres migration applied + verified live (cols `state`/`sel_key` + unique `ux_odds_state`); kicked `com.scrapamoja.live` from the MAIN checkout. No data migration, launchd unchanged.
