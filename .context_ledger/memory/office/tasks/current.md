# Current Task (overwrite each session)

Holds exactly one task — the one being worked on right now. Set it at
session start (protocol Step 3), clear it at session end (Step 15). If
you find a stale in-progress entry here, a prior session died mid-task —
its roster row (if left behind) says who was here; check the session
entry and backlog before starting.

- **Session:** Otieno (S023)
- **Task:** DIAGNOSE results lag — finished games unscored for hours despite 30-min results poll.
- **Status:** DIAGNOSED (read-only, live local-PG). Root cause found; awaiting operator decision on fix approach before building.
  - Only results source = statisticfeed `v1/Game` (`fetch_result`, scraper.py:1103). Covers major leagues fast: scored games resolve 97% within 6h of start, **none >12h** (n=95, last 2d). Returns 204 "no data" for MINOR leagues.
  - 78 eligible-pending now (started >2.5h, unscored, not-alt): 62 in 6–24h, 3 >3d. Leagues of the 62: France National 1 (20), China D-League (8), Algerian Champ (7), Portugal D2 Women (4), Belgium D1 (4), Angola (4), China NBL (4), Algerian Women (4), NBA G-League (3)… = lower divisions statisticfeed won't resolve (Kofi/S006 Follow-up 4/6).
  - `away_team_id IS NULL` filter excludes 0 — NOT the cause. Backoff never throttles <24h — NOT the cause.
  - **The live score is never captured.** No scheduled job scrapes the live board (`list_live`): the 3 jobs are prematch scrape / prematch odds re-poll (`--no-results`) / `results --auto`(statisticfeed). For stuck games `event_states` = 1 prematch row (`not_started`, no score), `statistics`(live-only) empty; only `odds_snapshots` populated.
  - After a minor-league game ends it drops off BOTH LineFeed+LiveFeed (probed: "Game is not found in Sports!"), and statisticfeed never has it → result unrecoverable post-game. So "sites have live scores but we fail to get results on time" is literal: we never watch the live board, and our only results feed skips these leagues.
  - FIX OPTIONS (operator's call): (A) add a betb2b live-capture job — poll `list_live` every few min, record live SC to `event_states`, promote last-seen final score to `result_status=3` (coverage `result_live`) when a tracked game finishes; same source/ids, direct-mode (geo-safe), reuses `poll.py`/`list_live`; fixes future games, can't recover already-lost ones. (B) flashscore results fallback (cross-source match by teams+date; needs a browser → not geo-safe here). Recommend (A). Related: B-2026-10-03-4 (statisticfeed stricter/slower than feed).
