# Current Task (overwrite each session)

Holds exactly one task — the one being worked on right now. Set it at
session start (protocol Step 3), clear it at session end (Step 15). If
you find a stale in-progress entry here, a prior session died mid-task —
its roster row (if left behind) says who was here; check the session
entry and backlog before starting.

- **Session:** Jomo (S021)
- **Task:** Scraper service down — diagnose + restore.
- **Status:** RESOLVED. Scheduled jobs failed every run since 2026-12-09 19:03 (plists reinstalled with `BETB2B_STORE_MODE=mirror` + empty `BETB2B_DB_PATH` → `unable to open database file`; scrape rc=1, results rc=0 silent). Operator reinstalled in auto mode (direct to local Postgres). Verified: `results` run (runs 4968–4970) + full scrape **run 4972, 200 events, 37080 markets, mode=auto, rc=0**; `odds_snapshots` newest `captured_at` Nov 30 23:11 → **Dec 10 18:04 UTC**. Hardening filed B-2026-12-10-1.
