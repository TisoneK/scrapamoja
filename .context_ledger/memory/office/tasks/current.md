# Current Task (overwrite each session)

Holds exactly one task — the one being worked on right now. Set it at
session start (protocol Step 3), clear it at session end (Step 15). If
you find a stale in-progress entry here, a prior session died mid-task —
its roster row (if left behind) says who was here; check the session
entry and backlog before starting.

- **Session:** Otieno (S023)
- **Task:** DIAGNOSE results lag — finished games unscored for hours despite 30-min results poll.
- **Status:** BUILT + PUSHED (`ee5f2fa`, PR #5 → main) + verified live. Operator chose approach (A), betb2b live capture. Awaiting OK to DEPLOY (merge PR #5 + reinstall jobs incl. new `com.scrapamoja.live` from the MAIN checkout — B-2026-12-10-1 lesson: never the worktree, which has no .env).
  - SHIPPED: `results <skin> --live` (cli/main.py `_capture_live_results`) → scrape live board (lean: h2h/stats/stat_id features off), persist live scores to event_states, then `store.promote_live_results`. Promote gate: result_status NULL + past 2.5h + not alternative + statisticfeed gave up (`result`/`not_offered` coverage) + has a live-score event_states row. Finish = period label 'Game finished' (`_live_period_is_final`, promote even while still listed) OR dropped off the live board (not in currently_live_ids). record_result(status=3) (placeholder guard applies) + `result_live` coverage marker. Read live score across skins (score is universal). New launchd job `com.scrapamoja.live` every 5 min (LIVE_EVERY=300) in scripts/schedule.sh (4th job; install/uninstall/show/dispatch all updated).
  - VERIFIED: 11 new tests both backends (test_betb2b_coverage.py) + full 473 suite green. Live: 93–95 live scores/pass (~80s), promote SQL clean on Postgres. Caught+fixed a Postgres boolean bug (`is_live = 1` → `COALESCE(is_live,FALSE)=TRUE`) the SQLite-only test backends missed — LOG AS FLAW.
  - SCOPE: forward-only (game must be seen live before it drops off). The ~62 already-stuck games ended pre-feature → unrecoverable from source; `results --set ID=H-A` for those. FOLLOW-UP ideas: period-aware promotion already uses 'Game finished'; tune LIVE_EVERY for buzzer accuracy; consider extending to other sports.
  - ORIGINAL DIAGNOSIS (kept):
  - Only results source = statisticfeed `v1/Game` (`fetch_result`, scraper.py:1103). Covers major leagues fast: scored games resolve 97% within 6h of start, **none >12h** (n=95, last 2d). Returns 204 "no data" for MINOR leagues.
  - 78 eligible-pending now (started >2.5h, unscored, not-alt): 62 in 6–24h, 3 >3d. Leagues of the 62: France National 1 (20), China D-League (8), Algerian Champ (7), Portugal D2 Women (4), Belgium D1 (4), Angola (4), China NBL (4), Algerian Women (4), NBA G-League (3)… = lower divisions statisticfeed won't resolve (Kofi/S006 Follow-up 4/6).
  - `away_team_id IS NULL` filter excludes 0 — NOT the cause. Backoff never throttles <24h — NOT the cause.
  - **The live score is never captured.** No scheduled job scrapes the live board (`list_live`): the 3 jobs are prematch scrape / prematch odds re-poll (`--no-results`) / `results --auto`(statisticfeed). For stuck games `event_states` = 1 prematch row (`not_started`, no score), `statistics`(live-only) empty; only `odds_snapshots` populated.
  - After a minor-league game ends it drops off BOTH LineFeed+LiveFeed (probed: "Game is not found in Sports!"), and statisticfeed never has it → result unrecoverable post-game. So "sites have live scores but we fail to get results on time" is literal: we never watch the live board, and our only results feed skips these leagues.
  - FIX OPTIONS (operator's call): (A) add a betb2b live-capture job — poll `list_live` every few min, record live SC to `event_states`, promote last-seen final score to `result_status=3` (coverage `result_live`) when a tracked game finishes; same source/ids, direct-mode (geo-safe), reuses `poll.py`/`list_live`; fixes future games, can't recover already-lost ones. (B) flashscore results fallback (cross-source match by teams+date; needs a browser → not geo-safe here). Recommend (A). Related: B-2026-10-03-4 (statisticfeed stricter/slower than feed).
