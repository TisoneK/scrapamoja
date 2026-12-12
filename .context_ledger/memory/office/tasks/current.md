# Current Task (overwrite each session)

Holds exactly one task — the one being worked on right now. Set it at
session start (protocol Step 3), clear it at session end (Step 15). If
you find a stale in-progress entry here, a prior session died mid-task —
its roster row (if left behind) says who was here; check the session
entry and backlog before starting.

- **Session:** —
- **Task:** (none — office idle)
- **Status:** No active task. Last session: Otieno (S023) closed out 2026-12-11 — results-lag fix DELIVERED + DEPLOYED live. Root: the results pass read final scores ONLY from statisticfeed `v1/Game`, which 204s minor leagues (France National 1, China D-League, G-League…), and NO job scraped the live board → those games' live scores were never captured and are unrecoverable post-game. Fix (`ee5f2fa`, PR #5 merge `9a85d6a`): `results <skin> --live` scrapes the live board, records live scores, and promotes the last-seen live score to `result_status=3` (+`result_live` coverage) for finished games statisticfeed gave up on (finish = board 'Game finished' label or dropped off the board); new 5-min launchd job `com.scrapamoja.live`. 11 new tests both backends + full 473 suite green; verified live (93–95 scores/pass); deployed from the MAIN checkout (4 jobs, auto mode), launchd live run rc=0. FORWARD-ONLY: the ~62 already-stuck games ended pre-feature, unrecoverable from source (`results --set ID=H-A` or engine scores). Logged a flaw: dual-backend tests are SQLite-twice so a Postgres boolean bug slipped through (caught by live run). B-2026-12-10-1 still open. See agents/sessions.md Session 23.
