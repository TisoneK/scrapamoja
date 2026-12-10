# Backlog (work queue — actionable items only)

The queue of work a session can pick up and **do**. One row per item, in
its priority table. It is a queue, not a knowledge base: the test for a
row is "can an agent start on this and finish it?" If the answer is no —
it's a finding, an open question, an advisory "should we…?", a deferred
"someday" idea — it belongs in [`parking-lot.md`](parking-lot.md), not
here. Writing discoveries into the backlog is how a queue turns into a
57-row document nobody can work from.

**Done = delete the row. Stale = delete the row.** The backlog holds
open, actionable work only. When an item is finished, delete its row —
the completion record is the finishing session's `agents/sessions.md`
entry and the commit, never a tombstone here. When an item stops
mattering, delete it too; if it still carries information worth keeping,
move it to the parking lot first. Git history keeps every removed row,
so deleting loses nothing. (The one thing you must not do is delete a row
whose work is genuinely still open and recorded nowhere else — a row
vanishing from the diff with no session entry or promotion behind it is a
dropped handoff, not cleanup. Legacy checkbox-format backlogs:
`ledger-mem closeout` sweeps checked-off `- [x]` tombstones a session
left behind — dry run by default; `--confirm` deletes.)

**The queue is capped at ~20 rows** (`backlog_cap` in
`workflows/history.conf`; `ledger-mem check` warns past it). Twenty is a
working set, not a limit to fill. When you'd add a 21st actionable item,
prune one first: the lowest-value open row goes to the parking lot
(deferred, still valuable) or is deleted (no longer relevant) — never a
row you can't justify dropping. A queue you can hold in your head beats
a comprehensive one you can't.

**Only actionable work, and context lives where the work is.** Every row
gets a stable **ID** — `B-<added YYYY-MM-DD>-<n>`, n = that date's next
sequence in the file — and a **Summary** cell that says what to *do*, not
everything known about it. A fresh agent should be able to start from the
one line; the deep context belongs in the linked issue, PR, ADR, or
parking-lot finding the row points at, not packed into the cell. Keep
status qualifiers short ("partial", "blocked on X"). Don't append
research narrative to a row to "preserve" it — that's the parking lot's
job.

**Priority is the table an item sits in (High / Medium / Low), and it is
dynamic.** Only the top of the queue really matters — when you start a
session, the handful of High rows (roughly the top 3–5) are the work; the
rest is context, and a row that has sat in Low for many sessions is a
candidate for the parking lot, not a permanent resident. When unsure
between two tables, pick the lower one; promoting a row later is cheap,
and a backlog where everything is High says nothing.

This backlog belongs to the **current office**. When the office closes,
open items do not carry over implicitly — the closing session re-seeds
into the new office's backlog **only items with an active owner or a
clear next step**; everything else is recorded in the permanent record
(`history/office-<NNN>.md`, "Open threads") or parked. A re-seeded row
describes the work in plain words and never cites the old office's
session numbers or codenames.

Full spec: `.context_ledger/core/schemas/ledger-schema.md` →
"The backlog: a capped work queue" and "The parking lot".

## Open Items

### High Priority

| ID | Summary |
|----|---------|
| B-2026-10-03-1 | **linebet live re-verification with the fixes in place, in a rested window.** The cookie-header fix (`ec05ca0`), the burst-halt (`fb32cd1`/`6fa14bb`) and the pre-harvest grid wait are in but not yet proven end-to-end: tonight's address was rested by the guard after repeated challenges. Run the stored run (`scrape linebet scheduled --sport basketball --timeout 3600`), then a second run with no person present, then watch `python -m src.security status` and the per-skin rows from the Kenya brief's section 7 query. Also re-run **melbet** (its loop run was killed mid-scrape by mistake; earlier data intact). |
| B-2026-10-04-2 | **Quota monitor is blind to the real ceiling (now low-urgency after the local-PG cutover, ADR-7).** The scraper no longer writes Neon on the operator machine (writes go to local Postgres), so the live `DiskFull` incident is resolved for production. Still a latent bug for standalone / `mirror` / `BETB2B_CLOUD_RETENTION=1` use: `quota` sums ~170 MB table sizes and reports OK while a provider refuses writes over cap (the size sum can't see WAL + un-GC'd history). Scraper fix if that mode returns: make the quota pass fail loud on a real rolled-back write probe (as `store_fallback._probe_primary_writable` does), not just the size read. Also still open: decide whether per-stat sub-games (~half the requests per event) are worth keeping for every league. |



### Medium Priority

| ID | Summary |
|----|---------|
| B-2026-12-10-1 | **Scheduler silent-failure hardening (S021 incident).** 2026-12-09 reinstall set `BETB2B_STORE_MODE=mirror` + empty `BETB2B_DB_PATH` → every scheduled run opened a SQLite mirror at an empty path (`scrape` rc=1 `unable to open database file`, `results` rc=0 silent) ~1 day; no odds to Postgres Nov 30→Dec 10. **DONE (`9b5f33e`): `scripts/schedule.sh install` is now .env-driven + preflight-validated and never writes empty env keys** — bare install → auto → Postgres; mirror-without-path / invalid-mode / remote-without-URL refused at install. REMAINING: (1) `store_fallback._resolve_mirror_path` treat empty-string `BETB2B_DB_PATH` as unset so the clear guard fires instead of a raw SQLite error (defence for configs set outside schedule.sh); (3) `results --auto` return non-zero on persistent primary-write failure so `launchctl list`/monitoring catches an outage (rc=0 masked this one). Related B-2026-10-04-2. |
| B-2026-11-01-1 | Add indexes on FK-referencing columns so bulk deletes/joins don't seq-scan: `h2h_period_scores.h2h_game_id` and the `*.event_id` children of `events` (coverage, event_states, h2h_games, match_stats, odds_snapshots, period_scores, player_stats, statistics, sub_games). A keep-today-only delete hung 23 min without them (see inefficiencies 2026-11-01); workaround was `session_replication_role=replica`. |
| B-2026-10-04-3 | Declare restricted machines: set `SCRAPAMOJA_GEO_RESTRICTED=1` in the `.env` of every machine outside the allowed countries (set on the operator's Mac 2026-10-04; ADR-2). Consider auto-detecting from a one-time egress-country lookup, and add a pre-commit/CI check that no script opens a browser page without calling `require_page_access` (new scripts under `src/sites/betb2b/scripts/` and `src/sites/linebet/scripts/` must). |
| B-2026-10-04-4 | The legacy `statistics` table (verbatim blobs from live matches) is superseded by `match_stats`/`player_stats`; decide whether to drop it and the live-only `_enrich_with_stats`, or map live statistics into the new tables. Today it is written only for live matches and is empty in Neon. |
| B-2026-10-03-4 | statisticfeed (H2H) is stricter than the feed path — measured: with a fresh clearance both answer JSON, at ~4 minutes the H2H endpoint served the interstitial while the feed still answered. The H2H pass also runs minutes into a scrape. Options: run it earlier (right after discovery), refresh the session (force re-bootstrap) before it, and retry the batch once after a refresh instead of leaving `not_attempted`. |
| B-2026-10-03-5 | **Cross-process drain DONE (S018, `7838030`): `betb2b drain-outbox` command drains the on-disk outbox to primary regardless of in-memory state.** REMAINING: (1) **inline-replay deadline** — after a failed primary write the queued ~1.8 MB payloads replay inline over a marginal link (measured 338 s one payload, 767 s total, rc=0 here); the 60 s drain budget is checked only *between* payloads, so one slow replay can't be interrupted. Fix: segment replay payloads or make `store_orm.persist_result` replay deadline-aware (the explicit out-of-persist command now exists and is the other half of this). (2) unexplained **exit 1** on the original host (needs that host's console log; first seen on Lameck-Windows). (The 858 outage-window rows that prompted this were drained to Postgres by the operator via `betb2b drain-outbox` on 2026-11-28 — fix confirmed in prod.) |
| B-2026-10-03-10 | 78 remaining undefined-name sites (`ruff check src --select F821`): latent NameErrors inside function bodies — `MessageType` (10, interrupt_handling), `request` (navigation/plugin code), `Adaptation`/`nx` (navigation/route_adaptation.py), `BrowserSession`, `params`, `get_component_info`... Each needs its function read; not mechanical. |
| B-2026-10-03-12 | Rotate the bore.pub proxy password — it was shared in an agent chat. Lives in `memory/secrets/betb2b-proxy` and the (gitignored, commented-out) `src/sites/betb2b/.env`. Operator rule: the proxy is for the website/browser bypass only, never for API calls. |
| B-2026-10-03-13 | Storage-quota monitor limit for Neon — partial: `BETB2B_DB_LIMIT_MB=1000` is now set in the local `.env` and shipped in `.env.example`; any DEPLOYED worker/service env (Railway or other) still defaults to 500 MB (the Supabase limit) and needs it set. Neon free = 1 GB storage / 100 compute-hours. |
| B-2026-10-03-14 | `ledger-mem lint --tree` can never pass in this repo: it flags the `.context_ledger/` routing paths inside `AGENTS.md`/`CLAUDE.md` (the ledger's own entry-point files). 262 ADR citations were stripped from product files this session (0 left); the 40 entry-point path hits remain. See the flaws log for the suggested upstream fix. |
| B-2026-10-03-15 | Live-verify the security package on a real challenge. Done 2026-10-17 on the Kenya box (evidence in S008 session log): warm-up from allowed-country egress, profile reuse by headless runs, real gcore challenges detected → one cleared via `wait_for_clearance` (3s) → tier escalation → cooldown → fail-loud, and the fallback store catching a `DiskFull` primary. Still to exercise end to end: **HUMAN_HANDOFF with a person at the screen** (background runs are non-interactive by design, so the rung is skipped) and a stored linebet run that passes gcore to completion. |
| B-2026-10-03-16 | linebet: decide whether it is worth supporting. Its website is country-blocked (US) and Gcore WAAP browser validation challenges non-browser clients (ADR-28); the scraper's headless Chromium fails it. Keep linebet last in `BETB2B_FALLBACK_SKINS`; any browser-session approach (operator-validated headed browser, requests kept inside it) needs the operator's go-ahead. |

### Low Priority

| ID | Summary |
|----|---------|
| B-2026-10-15-1 | Framework-wide text I/O without an explicit encoding, outside the scraper path. Done: scraper/test/HAR/security side, snapshot tools, `src/storage/adapter.py`, telemetry JSON/archival stores (4284f46). Remaining: ~91 bare `open()`/`read_text()`/`write_text()` sites in ~25 files — `src/sites/base/template/migration.py` (11), `sites/base/development.py` (7), `telemetry/configuration/alert_thresholds.py` (6), `sites/_template/flow_discovery.py` (5), `selectors/rollback_utils.py` (5), `telemetry/configuration/storage_config.py` (4), plus 2-3 each in navigation/selectors/resilience/stealth modules and `telemetry/security/data_protection.py`. Walk each read and its write pair; no gate suite covers most of them. |

<!-- TEMPLATE — add one ACTIONABLE row to the matching priority table
     (a finding, question, or someday idea goes in parking-lot.md instead):
| B-<YYYY-MM-DD>-<n> | <what to DO, one line, pointing at the issue/PR/
      parking-lot finding for detail — not the full context> |
-->
