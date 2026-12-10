# Current Task (overwrite each session)

Holds exactly one task — the one being worked on right now. Set it at
session start (protocol Step 3), clear it at session end (Step 15). If
you find a stale in-progress entry here, a prior session died mid-task —
its roster row (if left behind) says who was here; check the session
entry and backlog before starting.

- **Session:** —
- **Task:** (none — office idle)
- **Status:** No active task. Last session: Jomo (S021) closed out 2026-12-10 — scraper service restored. Scheduled jobs failed every run since 2026-12-09 19:03 (plists had `BETB2B_STORE_MODE=mirror` + empty `BETB2B_DB_PATH` → `unable to open database file`; scrape rc=1, results rc=0 silent; no odds to Postgres Nov 30→Dec 10). Operator reinstalled auto mode; verified full scrape **run 4972, 200 events, mode=auto, rc=0**, odds fresh to Dec 10 18:04 UTC. Hardened `scripts/schedule.sh install` (`9b5f33e`): .env-driven, preflight-validated, no empty env keys. REMAINING (B-2026-12-10-1): store_fallback empty-path guard + `results --auto` non-zero rc on write failure. See agents/sessions.md.
