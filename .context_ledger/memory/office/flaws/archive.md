# Flaws Log — archive (verbatim moves from log.md)

Entries below were explicitly marked `RESOLVED` / `superseded` / fixed in
the live log and moved here verbatim (no edits), per the log's pruning
rule (`ledger-mem prune --apply`). Startup reads only the live log; this
archive stays in git, grep-able.

## 2026-10-03 — Noor / claude-sonnet-5-5 (Session 1)

- **Flaw:** a core migration done from memory of the protocol instead of the protocol: stale kickoff read, no edition read, check-in after reading, no claim/release, no gates, no upstream check, no flaw/preference/ai-models bookkeeping, and the migration reported "complete" three times while pieces were missing. The operator had to say so twice.
- **Symptom:** `ledger-sync status` named a local sibling clone as the update source ("source: 2.0.3"), and that read as "current"; public upstream was already 2.0.4 (a Windows-port fix the operator's Windows box needed). `migrate` also leaves the root `AGENTS.md`/`CLAUDE.md` on the old shape without saying so.
- **Root cause:** `status` reports the best *reachable* source without saying it may be stale, and `migrate` prints only a fill-facts list, not a checklist of what a finished migration includes (office close, entry-point regeneration, upstream check).
- **Suggested fix:** `ledger-sync status` should print "local sibling clone — not checked against the package remote" when the source is a sibling directory; `migrate` should end with an explicit done-list (core version vs upstream, entry points regenerated or left, office size vs `office_size`).
- **Status:** open


- **Symptom:** S003 pushed a commit while `ledger-gates run pre-commit` had FAILED (6 tests), because the gate output was piped through `tail` inside an `&&` chain, which masked the exit code.
- **Root cause:** gate result checked via pipeline, not `$?`/`pipefail`.
- **Suggested fix:** run the gate on its own line and test its exit status before committing; fixed forward within the session (next commit restored green).
- **Status:** fixed

---
## 2026-10-04 — Imani (S005) / claude-sonnet-5-5 (Session 5)

- **Flaw:** (1) The protocol had no rule against loading a geo-blocked site's pages from a restricted machine; an unattributed browser-path run on the operator's Mac recorded country blocks and rested the skin's feed runs. (2) The office was closed and reset *while this session was working*: its roster row vanished, a different agent took the same name (Mei, S004), and a later session note was appended to the end of `sessions.md` — which was now that agent's entry.
- **Symptom:** (1) `geo_block` for betwinner and linebet at 05:29-05:39 on a US machine; direct runs refused with "in cooldown". (2) a "Follow-up 8" bullet sitting inside S004's entry.
- **Root cause:** (1) policy lived in people's heads, and the guard's cooldown is per site, not per access path. (2) appending to the file tail without re-reading roster/sessions after a long gap; `ledger-history close` happened under a live session with no signal to it.
- **Suggested fix:** (1) done — ADR-2, `egress.py`, rule 18, override. (2) before every append to an append-only log re-read its tail and the roster; `ledger-history close` should refuse (or warn loudly) while a non-clocked-out row exists on the roster.
- **Status:** (1) fixed; (2) corrected in-session by checking in as Imani (S005) and a correction line in this session's entry; protocol-level fix open (core).

---
## 2026-12-11 — Otieno (S023) / claude-opus-4-8 (Session 23)
- **Flaw:** new store SQL used `is_live = 1`; failed on Postgres (`operator does not exist: boolean = integer`) — `event_states.is_live` is INTEGER in the raw-SQLite schema but BOOLEAN under the ORM/Postgres schema. The dual-backend tests did NOT catch it: the `conn` fixture's "orm" param is SQLite-via-`DATABASE_URL=sqlite://`, so BOTH test backends are SQLite. Caught only by a live run against the real local Postgres.
- **Symptom:** `results --live` promote pass logged `WARNING: live capture failed: operator does not exist: boolean = integer` (rc still 0 — best-effort), promoting nothing. Would have silently never scored a single live-sourced result in production.
- **Root cause:** test "both backends" is really "SQLite twice." Postgres-only typing (boolean vs int, operator availability) is invisible to the suite. Fixed SQL to the codebase's portable idiom `COALESCE(is_live, FALSE) = TRUE` (as `events_needing_results` already uses `= FALSE`).
- **Suggested fix:** (a) a smoke-test backend that is real Postgres (CI service container) so boolean/type/operator drift is caught; or (b) a lint for raw `= 0`/`= 1` against known BOOLEAN columns in store SQL; meanwhile (c) rule of thumb: boolean columns always `COALESCE(col, FALSE) = TRUE/FALSE`, never `= 1`/`= 0`. Verify new store SQL with a live Postgres run, not just the suite.
- **Status:** fixed in-session (`ee5f2fa`) + verified clean on live Postgres; test-infra gap (SQLite-only "orm" backend) open.
