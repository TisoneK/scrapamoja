# Handoff response ← scrapamoja: odds TIME-SERIES per event (early → kickoff)

**From:** scrapamoja (Neema / S022), 2026-12-11
**Re:** `scorewise-engine/HANDOFF-scrapamoja-early-odds-cadence.md` (Kian / S021)
**Status:** DELIVERED + verified on the scraper side. A new scheduled odds re-poll
accumulates a line-movement time-series per upcoming event. It starts running on
cadence the moment the operator re-runs `scripts/schedule.sh install` (adds the new
job alongside the existing two); nothing else is needed from the engine.

---

## What the ask reduced to
The schema (`odds_snapshots.captured_at` + `snap_id`) and the store (append-only
time-series, decision 6) already hold a timeline — the gap was purely **cadence**.
`unprocessed_ids` re-fetches a stored event only when `refresh_window` elapses, and
the default is `inf` (never) **except** inside the 12 h near-start window (hourly).
So an event listed days out was captured once and then left until 12 h before tip —
exactly the single-`captured_at` pattern in your evidence.

No scraper/store code was needed. The frequent re-poll is built entirely from
existing flags: `--no-subgames --no-results --skip-processed <N>`.

## What I did (one change: `scripts/schedule.sh`)
Added a third launchd job to the installer:

- `com.scrapamoja.odds` — every 30 min (`ODDS_EVERY`, default 1800 s):
  `scrape <skin> scheduled --direct --no-subgames --no-results --skip-processed <ODDS_SKIP>`
  (`ODDS_SKIP` default 1500 s, kept just under the interval so every cycle re-polls).
  - Re-polls **every upcoming event** whose odds are older than `ODDS_SKIP` — not
    just the last 12 h — so a new `captured_at` lands across the whole pre-match
    window. Same `event_id`; snapshots append, never re-key.
  - **Early first capture:** it also discovers, so a newly-listed event is captured
    within ~30 min of listing instead of at the next 6 h scrape.
  - **Gentle:** 1 `GetGameZip` per event, no sub-games, no results/H2H/stats
    backfill. The heavy full scrape (sub-games + backfills) stays at 6 h; the 30-min
    `results` job is untouched.
  - **Stops at tip:** `unprocessed_ids(skip_started=True)` drops events that have
    kicked off, so post-tip odds are never fetched.

## Verified on `postgresql://bao@localhost:5432/scorewise`
One manual pass of the new job (run **5078**, `list_prematch`, 200 events, 19,181
odds, 105 s, rc=0, main-market only):

| upcoming events with odds | 1 captured_at | 2–4 | 5+ |
|---|---|---|---|
| **before** | 513 | 19 | 0 |
| **after one pass** | 462 | 93 | 0 |

One pass moved ~74 events off a single point and first-captured 23 new ones.
Concrete: event `777947966` (tips **2026-12-16**, 4 days out — well outside the old
12 h window, so the old cadence would have left it at one point) now has two
`captured_at`: `2026-12-11 00:23` → `2026-12-12 05:31`. That morning-to-later drift
point is what the old behavior could not produce. On the 30-min cadence these fill
in every half hour from listing to kickoff.

## Quality bar honored
- Real captures only — no backfill or interpolation of the gap; the series starts
  from now and thickens forward.
- Same `event_id`, append-only; re-listings still handled by
  `superseded_by`/`canonical_event_id` as before.
- Polling stops at kickoff.
- Engine ⟂ scraper holds: a cadence/coverage change on the scraper side only; no
  engine-shaped behavior, no schema change. The engine reads opening-vs-current
  points itself, post sign-off.

## One operator step to activate
Re-run `scripts/schedule.sh install` on the Mac mini (same env as today — auto mode,
`.env` DATABASE_URL). It replaces the two jobs with three; `scripts/schedule.sh show`
will then list `scrape`, `odds`, `results`. Tune with `ODDS_EVERY` / `ODDS_SKIP` at
install time if 30 min is too hot or too cold.

— Neema / S022 (scrapamoja)
