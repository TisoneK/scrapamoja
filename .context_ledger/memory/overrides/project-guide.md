# Project Guide — Scrapamoja (project-owned)

Moved verbatim from the root `AGENTS.md` when the ledger core moved to 2.0.3
(that file is regenerated from the core template on every core update, so
project text cannot live there). Read this right after your edition: it is the
architecture, the BetB2B rules (11-19 below) and the key-files map. The generic
protocol rules the old `AGENTS.md` repeated (1-10) are dropped — the 2.0.3
floor files and `kickoff.md` state them. One project-specific note from them:
`ledger-mem lint --tree` flags the `.context_ledger/` routing paths inside
`AGENTS.md`/`CLAUDE.md` (the entry-point files); that is known and accepted.

## Project Overview

**Scrapamoja** (package name: `scorewise-scraper`) is a production-grade,
Python 3.12+ web scraping framework with a semantic selector engine,
adaptive failure recovery, and multi-site support. It is designed to
scrape sports-betting sites for odds data, handling anti-bot measures,
geo-blocking, and selector drift.

### Core Architecture

```
src/
├── api/                    # FastAPI control plane (feature flags, failures, audit)
├── browser/                # Browser lifecycle, stealth, fingerprinting, sessions
│   └── profiles/           # Persistent named Chromium profiles + warm-up CLI (site-agnostic)
├── config/                 # Global settings (settings.py)
├── core/
│   ├── shutdown/           # Graceful shutdown coordinator
│   └── snapshot/           # Browser-state capture system (screenshots, HTML, artifacts)
├── extraction/             # Data extraction mode router
├── extractor/              # Field-level extractors (text, numeric, date, list, attribute)
├── interrupt_handling/     # SIGINT/SIGTERM handling, checkpointing, resource cleanup
├── navigation/             # Page navigation, route discovery, path planning, proxy management
├── network/                # HTTP client (httpx), HAR export/replay, proxy management, session harvesting
├── observability/          # Events, logger, metrics
├── resilience/             # Retry, circuit breaking, failure classification, abort management
├── security/               # Block detection/classification, response ladders, cooldown ledger, challenge handling
├── selectors/              # Semantic selector engine (CSS, XPath, text-anchor, adaptive, fallback chains)
│   ├── adaptive/           # Adaptive engine: confidence scoring, failure detection, DOM analysis, snapshot capture
│   │   ├── api/            # FastAPI sub-app (health, audit, failures, triage, confidence, feature flags)
│   │   ├── db/             # SQLAlchemy models + repositories (SQLite)
│   │   └── services/       # Business logic (failure detection, stability scoring, DOM analysis)
│   └── websocket/          # WebSocket health client
├── sites/                  # Per-site scraper implementations
│   ├── _template/          # Template scaffolding for new sites
│   ├── base/               # Base classes (BaseSiteScraper, plugin system, config management)
│   ├── betb2b/             # ★ BetB2B family base scraper (parameterised by skin YAML)
│   ├── flashscore/         # Flashscore scraper
│   ├── github/             # GitHub scraper (example)
│   ├── linebet/            # Linebet-specific scraper (legacy; being absorbed into betb2b/)
│   └── ...                 # quotes, wikipedia, direct
├── stealth/                # Anti-detection (fingerprinting, behavior simulation, consent handling)
├── storage/                # Storage adapter
├── telemetry/              # Telemetry system (collectors, processors, reporting, alerting, storage)
└── utils/                  # Shared exceptions
```

### Key Design Decisions

| # | Topic | Summary |
|-----|-------|---------|
| 1 | Railway deployment | Deploy FastAPI control plane via Dockerfile; no scrape jobs in the API service |
| 2 | AccessProfile axis | Separate transport/access concerns (geo-gating, proxy, SW) from extraction mode |
| 3 | Linebet hybrid mode | Cookie-harvest → direct httpx polling of `/service-api/LiveFeed/` endpoints |
| 4 | DOM-primary extraction | BetB2B direct-API auth-header contract rotates (406); DOM extraction is the reliable primary path |
| 5 | `GetGameZip` market depth | Per-match `GetGameZip` is the reliable market-depth path for DOM-extracted events — refines decision 4 |
| 6 | Structured odds store | Scraped odds go into a time-series SQLite store (the full match model), not loose JSON |
| 7 | Scoped engine ingestion | One betb2b match → up to 9 scorewise-engine prediction scopes, each with its own totals line + scope-matched H2H |
| 8 | H2H scope contract | Team-total scopes zero the non-relevant team's H2H score — the engine always sums `home_score + away_score` |

### Scorewise-Engine Ingestion

`src/sites/betb2b/export/scorewise.py` turns one scraped event into up to **9**
engine `PredictRequest`s — one per `PredictionScope`. Each carries that scope's
own totals line (the rung whose **Over** price is nearest 1.85, and whose line
**must end in .5** — an engine rule) plus H2H matches whose scores match the
scope.

**Defaults come from `src/sites/betb2b/.env`** (gitignored; the CLI loads it, then the repo-root `.env`):
`BETB2B_SKIN` (currently `betwinner`), `BETB2B_SPORT`, `BETB2B_ACTION`, `BETB2B_TIMEOUT`,
`BETB2B_FALLBACK_SKINS`. The code's own fallback skin is `linebet`, which is geo-blocked from some
addresses. The examples below name `linebet` explicitly only to show the syntax. For the operator's
normal run, name no skin: `.venv/bin/python -m src.sites.betb2b.cli scrape --timeout 3600`.

```bash
# Scrape, store and ingest (all 9 engine scopes when the sub-games offer them):
python -m src.sites.betb2b.cli scrape linebet scheduled --sport basketball --ingest

# Sub-games (quarters, halves, per-stat groups) are fetched BY DEFAULT now.
# --no-subgames skips them (about 1 request per event instead of up to 12):
python -m src.sites.betb2b.cli scrape linebet scheduled --sport basketball --no-subgames
```

Every labelled sub-game of an event is fetched and its markets stored under a
scope: `QUARTER_n`, `FIRST_HALF`, `SECOND_HALF` for periods, `STAT_<NAME>`
(`STAT_REBOUNDS`, …) for per-stat groups. Unlabelled special groups carry no
stable label and are not fetched. Each stored odds row also carries `subject`
(`MATCH` | `HOME_TEAM` | `AWAY_TEAM`, totals ladders only) and `period`
(`FULL_TIME` | `HALF_n` | `QUARTER_n` | `PERIOD_n`) — vocabulary in
`src/sites/betb2b/labels.py`. The `coverage` table records, per event and on
change, whether each subject x period line and the H2H were `offered`,
`not_offered` (asked, source has none), `not_attempted` (never asked) or
`fetch_failed`. After each scrape, stored upcoming events with no H2H are asked
again (a "no H2H" answer waits 24 h). Matches already in the store **for the running skin** are skipped by default (`--refetch` fetches them again; `--skip-processed SECONDS` re-fetches those older than that) — brands price their own odds, so a match another skin stored is still fetched (ADR-5); live scrapes are never filtered. `scrape` prints a short summary (events, markets, H2H, totals coverage), not the data; `--json` prints the full result and `--output FILE` writes it. A stored match whose coverage shows a failed or never-attempted totals fetch is fetched again (at most once an hour, per skin). The results pass records a finished match's final score and its per-period scores (the source's `Result` total row is not stored as a period); a match the source has not resolved a week after kickoff is marked `result_status = -1` with a `result` coverage row of `not_offered` and is no longer asked. A played match's statistics are stored after the results pass: `match_stats` (team stats per period x stat — whole match `FULL_TIME`, then each quarter — with home/away values and an `is_percent` flag) and `player_stats` (one row per player x stat, `side` HOME/AWAY matched by team name); the feed is empty before a match, so upcoming events are not probed for it, and a finished match with none gets a `match_stats` coverage row (`not_offered`, asked again after 24 h for a week). H2H and stat-id probes remember the answer: an event that already has the data, or that the source answered "no data" for in the last 24 h (`not_offered` coverage), is not probed again — in the backfill passes and in the scrape itself (`probe_filter`). Finished matches that have a final score but no period scores (resolved before periods were stored) are looked up again once; a match the source has no periods for gets a `result_periods` coverage row of `not_offered`. The engine exporter still builds the nine
combined scopes only; per-team period lines are stored but not exported.

Auth: `$SCOREWISE_ENGINE_URL` + `$SCOREWISE_API_KEY` (sent as `x-api-key`, not
Bearer). Values live in `.context_ledger/memory/secrets/` — never in tracked files.

**The contract that is easy to break:** the engine's `s02_h2h_totals`
always computes `home_score + away_score`, whatever the scope. So a team-total
request must zero the other team's score, or the engine compares a ~229-point
game total against a ~109.5 individual line and calls everything OVER. Output
that is structurally perfect can still be semantically wrong here — the guard is
`src/sites/betb2b/tests/test_betb2b_export.py`, which simulates the engine's sum
per scope rather than inspecting fields.

### Data-quality rules (`src/sites/betb2b/data_quality.py`)

Added after the engine's audit of the store (`scorewise-engine/repos/engine/engine/SCRAPER_DATA_ISSUES.md`,
2026-10-04). Applied on every store write, both backends:

* `h2h_games.kind` = `h2h` (the event's two teams met) | `team1_form` | `team2_form` | `unmapped`;
  `team_aliases` maps a team's second backend id to its canonical one (learned by `resolve_team_aliases`
  from games that match on date + opponent + score; ambiguous ids stay unmapped).
* A game listed twice (same game id, or same date + teams + score) is stored once.
* Basketball placeholder scores (0-0, 20-0 / 0-20 forfeit token) are NOT results: H2H rows keep the row with
  NULL scores and `result_flag` = `no_score` | `forfeit`; an event finished with such a score gets
  `result_status = -2` and NULL scores (never `3`). Football/hockey 0-0 is real and untouched.
* A basketball game with a 0-0 / missing period row is stored with no period rows.
* An event's two teams get `teams.backend_id` from the H2H team list (matched by name, then by elimination);
  events whose teams still lack one are re-queued by `events_missing_h2h` (at most once per 24 h).
* No new odds/H2H are stored for an event already `superseded_by` another.
* A line the source stops offering is stored once as a suspended row (only for scopes that came back).
* Odds freshness: a stored match starting within 12 h is re-fetched when its odds are 1 h old
  (`store.NEAR_START_HORIZON` / `NEAR_START_REFRESH`, used by `unprocessed_ids` and the scheduler).

Existing rows: `python -m src.sites.betb2b.cli.main repair-data` (idempotent; run it against the hosted store
only with the owner's say-so).

### The BetB2B Family Scraper

The most important active work. `src/sites/betb2b/` is a **parameterised base scraper** for all BetB2B/1xbet-white-label bookmakers. Each brand is a thin YAML "skin" in `src/sites/betb2b/skins/<name>.yaml` — no Python changes needed to add a new bookmaker.

**Extraction mode:** Hybrid
1. Browser bootstrap once through an allowed-country proxy → harvest ~21 session cookies
2. `httpx`-poll the `/service-api/{LiveFeed,LineFeed}/...` endpoints directly (best-effort; 406 → DOM fallback)
3. DOM extraction as the drift-proof primary path when the API auth-header contract rotates

**Current skins:** linebet, 22bet, betwinner, melbet, megapari, 888starz, helabet, paripesa

**On-demand results (`results`, added 2026-10-10).** `python -m src.sites.betb2b.cli results <skin> --auto`
asks the source only for stored matches that should have finished (2.5 h after start) and have no result, uncapped
(the pass inside `scrape` is capped at 200, oldest first), then fills their period scores and statistics;
`--event ID` (repeatable) does just that stored match whatever its age. Direct mode only. `scripts/schedule.sh install`
sets up three launchd jobs: `com.scrapamoja.scrape` (full scrape + sub-games + backfills, every 6 h),
`com.scrapamoja.odds` (every 30 min: `scrape ... --direct --no-subgames --no-results --skip-processed <ODDS_SKIP>` —
a cheap main-market re-poll of every upcoming event whose odds are older than `ODDS_SKIP`, so `odds_snapshots` builds
a line-movement **time-series** per event from early listing to kickoff, not a single capture; 1 `GetGameZip`/event,
started events skipped), and `com.scrapamoja.results` (`results --auto`, every 30 min); `scripts/schedule.sh show`
lists them. The odds job is the concrete form of the engine's early-odds-cadence ask (handoff
`HANDOFF-scrapamoja-early-odds-cadence.md`, B-2026-10-11-2); it leans entirely on existing flags + `unprocessed_ids`'
`refresh_window` — no scraper/store change. Overrides at install: `ODDS_EVERY` (1800 s), `ODDS_SKIP` (1500 s; keep it
below `ODDS_EVERY` so every cycle re-polls).

**Matches the source does not cover** (small leagues, e.g. Philippines NCAA): `results --set ID=HOME-AWAY` fills a
score typed in by a person (stored as finished, plus a `result_manual` coverage row so it is never mistaken for a
source result); `results --give-up ID` closes a match out now (`result_status -1`) instead of after 7 days.

**Re-listed games** (`events.superseded_by`, `events.canonical_event_id`, 2026-10-11): a re-listed game keeps its old
rows (nothing is moved or deleted); `store.resolve_canonical` (run by `mark_superseded` after every write) sets
`canonical_event_id` = the final id (itself if never replaced) and flattens `superseded_by` chains to it. Group on
`canonical_event_id` to treat a re-listing as one game. A venue-less newer id supersedes a venue-bearing one only if it
is not a known sub-game id and has an H2H or >= 8 markets.

**`events.is_alternative`** (added 2026-10-10): true for the bookmaker's simulated "<League>. Alternative Matches"
(real team names, not fixtures, no result ever published). Set on every write by `store.mark_alternative` (from the
league name) and by `repair-data`; the results pass skips them. Consumers filter on the column.

### Per-Sport Scrapers (`src/sites/betb2b/sports/`) — ✅ Initialized 2026-07-18

The BetB2B backend tags every event with an integer `SI` sport id (1=Football,
3=Basketball, 4=Tennis, …). The `sports/` subpackage lets each sport customize
its scraper behavior without touching the base scraper:

* **URL slug.** `/en/line/basketball` vs `/en/line/football` — the browser
  bootstrap navigates here so the SPA loads the right championship tree and
  the service worker injects the correct per-sport cookies.
* **Feed query param.** The `sports=<SI>` filter is automatically added to
  `/service-api/{Line,Live}Feed/Get1x2_VZip` requests.
* **DOM selectors.** The drift-tolerance fallback extractor uses
  `dashboard-champ` / `dashboard-champ__game` / `dashboard-game-block__team`
  by default; sports with unusual layouts can override.
* **Market-group name overrides.** `G=1` is "1x2" on football (3-way) but
  "To Win Match" on basketball (2-way, no draw). `G=17` is "Total Goals"
  on football but "Total Points" on basketball. Each sport ships its own
  overrides that merge on top of `DEFAULT_MARKET_GROUPS`.
* **Event enrichment hooks.** Each sport can map period strings to numbers
  (e.g. "2nd quarter" → `minute=2`, "3rd set" → `minute=3`).

**Shipped sports:** `all` (no filter), `football` (SI=1), `basketball` (SI=3),
`ice-hockey` (SI=2), `tennis` (SI=4), `esports` (SI=20).

**Adding a new sport** = drop a 50-line module in `sports/` and register it in
`sports/registry.py`. No changes to `scraper.py` or `session.py`.

```python
from src.sites.betb2b import BetB2BScraper, BetB2BSkinConfig

skin = BetB2BSkinConfig.from_yaml("src/sites/betb2b/skins/linebet.yaml")
async with BetB2BScraper(skin, sport="basketball") as scraper:
    result = await scraper.scrape(action="list_prematch")
    # → bootstraps against /en/line/basketball, filters feed with sports=3,
    #   tags events with Sport.BASKETBALL, applies "To Win Match" overrides.
```

CLI:

```bash
python -m src.sites.betb2b.cli.main scrape --skin linebet --sport basketball --action list_prematch
python -m src.sites.betb2b.cli.main sports                # list registered sports
python -m src.sites.betb2b.cli.main info --skin linebet --sport basketball
```

Live validation against linebet basketball — **direct mode works out of the box**
from any non-flagged IP. betb2b/1xbet is multi-country; there is NO Kenya (or any
country) requirement — `allowed_countries` is empty by default (allow any egress).
A proxy is needed ONLY if your specific IP is on betb2b's WAF blocklist (datacenter/
ASN reputation, not geography — run `scripts/railway_geo_probe.py` to check). The
per-match data endpoint (`GetGameZip`) works even from many datacenter IPs:

```bash
# Direct mode (no proxy) — works from any non-flagged IP:
python -m src.sites.betb2b.scripts.validate_live --skin linebet --sport basketball

# Proxy fallback — ONLY if your IP is WAF-blocked. Any supported-country
# residential/other proxy in an allowed country works. Bore tunnels rotate:
export BETB2B_PROXY_URL=http://<host>:<port>
export BETB2B_PROXY_USER=<user>      # if the proxy needs auth
export BETB2B_PROXY_PASS=<pass>
python -m src.sites.betb2b.scripts.validate_live --skin <skin> --sport basketball
```

**Session 24 status (2026-07-21):** prematch DOM extraction solid (28 events,
100% teams / competition / market coverage, 50% H2H, 63.6 s scrape). Live DOM
extraction broken (70 events, garbled names, 0 markets, 0 scores). Only the
main "To Win Match" / "1x2" market is captured per event — `GetGameZip`
enrichment for the full market tree is the next HIGH-priority gap. CLI
argparse `%`-escape bug fixed (`5e1dfc3`) — was blocking all CLI commands.
See `reviews/2026-07-21-review.md` + `tasks/current.md` Session 25 plan.

**BetB2B platform infrastructure (researched 2026-07-18, H2H solved 2026-07-19):**
- White-label platform provider (Curaçao), powers 18+ betting brands
- Frontend: Microfrontend shell + betting app loaded via CDN (`v3.traincdn.com`). NOT Nuxt.js SSR (no `window.__NUXT__`)
- Backend: `/service-api/LiveFeed/` and `/service-api/LineFeed/` REST endpoints returning terse-key JSON
- All sister sites share the same odds feed, events, and markets; differences are branding + risk margins. Event ids are mostly, **not always**, identical across skins and over time: the bookmaker re-lists a match under a new (higher) id and the old id then returns nothing, and quarter/half/special "sub-games" appear in the league list as if they were matches. The store links re-listed matches (`events.superseded_by`) and drops sub-game ids
- Anti-bot: Cloudflare WAF, JS challenges, rate limiting, TLS fingerprinting, geo-blocking per skin
- API endpoints: `Get1x2_VZip`, `GetSportsShortZip`, `WebGetTopChampsZip`, `GetTopGamesStatZip`
- Response format: `{"Success": true, "Value": [{I, O1, O2, SN, SI, L, LI, S, SC, E[], AE[]}]}`
- **H2H / statistics:** `/service-api/statisticfeed/api/v1/Game/h2h?id={gameId}&lng=en&ref={partner}&fcountry={country}&gr={gr}` — fires at bootstrap on scheduled match pages. The `id` param is **NOT** the URL event ID; it's found in `GetGameZip` or `GetSubsOptionsForGame` responses. Skins vary `partner`/`gr`/`country` values (see YAML). See `docs/H2H_DISCOVERY.md` for full spec.

### Browser Profiles & Blockage Handling (`src/browser/profiles/`, `src/security/`)

Two framework-level, site-agnostic pieces; betb2b is the first user.

**Profiles** — a named, persistent Chromium user-data dir (`~/.scrapamoja/profiles/<name>/`,
override `$SCRAPAMOJA_PROFILE_DIR`) so cookies and a passed browser-validation survive between
runs and the site sees one long-lived browser instead of a new one each time. betb2b uses
`betb2b-<skin>` (`$BETB2B_PROFILE=off` → throwaway browser; a name → that profile). One process
per profile (pid lock); a busy profile falls back to a throwaway browser.

```bash
python -m src.browser.profiles list
python -m src.browser.profiles warmup betb2b-linebet https://linebet.com/en --proxy-env BETB2B_PROXY_URL   # headed, via the allowed-country proxy: pass the check by hand, close the window
python -m src.browser.profiles delete betb2b-linebet
```

**Security guard** — every response/page is classified (`src/security/detector.py`) as
`geo_block` · `js_challenge` (Gcore/Cloudflare/…) · `captcha` · `rate_limited` · `ip_banned` ·
`access_denied` · `auth_expired`, and each type has its own ladder (`policy.py`) instead of the old
"re-bootstrap on 403":

| Block | Ladder (attempt 1 → n) |
|-------|------------------------|
| `js_challenge` | wait for the page to self-clear → real Chrome (+masks) → headed Chrome → human handoff* → failover* → cooldown |
| `captcha` | stronger browser → human handoff* → failover* → cooldown (no third-party solver) |
| `geo_block` | proxy rotation* → failover* → cooldown — a browser change cannot fix a country block |
| `rate_limited` | cooldown (honours `Retry-After`, doubles per repeat) |
| `ip_banned` | proxy rotation* → failover* → cooldown |
| `access_denied` / `auth_expired` | refresh session once → (stronger browser) → cooldown |

\* only when available: a person at a terminal (`$SCRAPAMOJA_INTERACTIVE`) with a display; skins in
`$BETB2B_FALLBACK_SKINS`; a proxy pool. Unavailable rungs are skipped. Cooldowns persist in
`~/.scrapamoja/security/ledger.json` (`$SCRAPAMOJA_SECURITY_DIR`) so a fresh run does not walk
back into a site that just blocked the last one; a cooling site raises `SiteInCooldown` before any
request, and a site that stays blocked raises `SiteBlocked` (the CLI's skin fallback picks it up).
Browser tiers: bundled headless Chromium → installed Google Chrome headless → headed Chrome.

```bash
python -m src.security status          # per-site streak, escalation tier, cooldown left
python -m src.security clear linebet   # forget a site's blocks
```

Bare 403/406 from a feed endpoint are deliberately **not** treated as a block by the betb2b client
(406 is the known auth-header rotation; DOM extraction handles it). The direct-httpx calls made
inside `scraper.py` (not via `client.fetch`) are not yet guarded.

### Telemetry System (`src/telemetry/`) — ✅ Wired into betb2b

The framework has a comprehensive telemetry subsystem (`src/telemetry/`) with collectors,
processors, reporting, alerting, and storage (InfluxDB, JSON file, tiered).

**BetB2B integration:** `src/sites/betb2b/telemetry_integration.py` provides a
lightweight, self-contained `BetB2BTelemetry` class that emits structured JSON events
for every phase of the scrape lifecycle (bootstrap, feed poll, extraction, DOM fallback,
scrape-complete, error snapshots). It is wired into `BetB2BScraper.__init__` and called
at each lifecycle point in `scraper.py`. Fully customizable via constructor params:
`output_dir`, `enabled`, `snapshot_on_error`, `max_events_per_file`,
`include_captured_bodies`. Auto-flushes to rotating JSON files.

### Snapshot System (`src/core/snapshot/`) — ✅ Wired into betb2b

Browser state capture for debugging and drift detection:
- Context-aware organization: site/module/component/timestamp hierarchy
- Dual HTML capture: full page + element-specific
- Event-driven triggers: failure, timeout, extraction mismatch
- Normalization + diff for captured network responses
- Handlers: browser, session, scraper, selector, error, retry, monitoring, coordinator

**BetB2B integration (fully wired via `telemetry_integration.py`):**

1. **Success-path page snapshots** — `capture_page_snapshot()` is called during
   DOM fallback renders (live + prematch). The `render_dom_events()` method in
   `session.py` accepts an `_on_page_ready` callback that the scraper uses to
   capture a full-page HTML + screenshot snapshot via the framework's
   `SnapshotManager`, with a direct-HTML fallback if the manager is unavailable.

2. **Success-path result snapshots** — `capture_result_snapshot()` serializes
   every completed scrape result (events, markets, captures) into a timestamped
   JSON file under `data/telemetry/betb2b/result_snapshots/`. This enables
   diff-based drift detection across sessions without needing a browser.

3. **Error-path snapshots** — `capture_error_snapshot()` triggers on failures
   (DOM fallback errors, timeouts). Uses the framework's `SnapshotManager` with
   a JSON fallback when no browser page is available.

All snapshot paths are controlled by `snapshot_on_error` (default True) and
`snapshot_on_success` (default True) flags on `BetB2BTelemetry`.

### Match Detail Extraction (`src/sites/betb2b/extraction/match_detail.py`) — 🩺 Diagnostic Tool (2026-07-20)

**⛔ NOT the production data path.** This is a diagnostic/validation tool that
extracts rendered UI data from the BetB2B SPA match page via JS injection.
It exists to cross-check that our API extraction matches what the UI shows.

The **real production data pipeline** extracts all match data from API
endpoints (`GetGameZip`, `Get1x2_VZip`, etc.) — see `rules.py`:

| Category | Production Source | Status |
|----------|-----------------|--------|
| **Teams, scores, competition, status** | `GetGameZip` (`O1/O2`, `FS`, `L`, `SC`) | ✅ `rules.py` |
| **Period scores** | `GetGameZip` (`SC.PS[]`) | ✅ `_extract_period_scores()` in `rules.py` |
| **Markets/odds** | `GetGameZip` (`E[]/AE[]`) | ✅ `_extract_markets()` in `rules.py` |
| **Statistics** | statisticfeed API or `SC.ST` | ⏳ Optional enrichment (minor leagues return 404) |
| **H2H** | statisticfeed API | ✅ `discover_h2h.py` (separate script) |

**What the diagnostic tool extracts from the UI (for cross-checking):**

| Category | Items | BetB2B DOM classes |
|----------|-------|-------------------|
| **Scoreboard** | Teams, scores, competition, status, minute, event ID | `.scoreboard-intro__team .scoreboard-team-name__text`, `.scoreboard-scores__score`, `.scoreboard-scores__score--team-2`, `.scoreboard-status`, `.ui-game-timer__label` |
| **Period scores** | Quarter/half/set scores with labels | `--team-0` = home, `--team-1` = away, TH captions = period names |
| **Statistics** | Stats table rows (fouls, FG%, etc.) | `.scoreboard-stats-table-view-row`, `.scoreboard-stats-table-view-row__name` |
| **Market groups** | ❌ Lazy-loaded by SPA — not at page-ready | Vue component fetches via API after mount |
| **H2H sections** | ❌ Triggered by hover — not at page-ready | statisticfeed API popup |

**Key DOM analysis findings (discovered 2026-07-20):**
- BetB2B Vue SPA uses scoped CSS (`data-v-*`) that varies per build — cannot rely on data attributes
- Scoreboard is div-based (no `<table>` elements for scores). Structure: `scoreboard-intro__team` (home) → `scoreboard-intro__content` (scores) → `scoreboard-intro__team` (away)
- Home score uses bare `.scoreboard-scores__score` (no `--team-1` on home). Away uses `.scoreboard-scores__score--team-2`
- Period table: `--team-0` = home period scores, `--team-1` = away period scores. TH captions = period names (1st corner cell is empty)
- Competition names in `.scoreboard-section-block__title` or `.scoreboard-header__label`
- Team names may be duplicated in DOM across multiple scoreboard sections — MUST scope to `.scoreboard-intro__team` parent

**Usage:**
```python
from src.sites.betb2b.extraction.match_detail import extract_match_page
data = await extract_match_page(page)
# data.scoreboard, data.period_scores, data.statistics
```

**Limitations:**
- Markets and H2H are SPA-lazy-loaded — not available at `page-ready`. Need API call or interaction (hover).
- `scoreboard-intro__team` contains text nodes inside complex component hierarchy — `textContent` works but `innerText` differs slightly.

### Match UI vs API Comparison System (`src/sites/betb2b/scripts/compare_match.py`) — 🆕 Created 2026-07-20

Detects data gaps between what the match page UI renders and what our API
endpoints return. Produces a structured comparison report identifying what
data we are NOT collecting.

**Architecture:**
1. Bootstrap browser session → navigate to match page → JS extraction (same as `match_detail.py`)
2. Bootstrap a SECOND session with cookie harvest → poll 7 API endpoints for the same match
3. Gap analysis: compare UI categories vs API capability flags vs current collection status

**API endpoints polled:**

| Endpoint | Path | Purpose |
|----------|------|---------|
| GetGameZip (line) | `/service-api/LineFeed/GetGameZip?id=X` | Prematch game data + period scores |
| GetGameZip (live) | `/service-api/LiveFeed/GetGameZip?id=X` | Live game data + period scores |
| GetSubsOptionsForGame | `.../GetSubsOptionsForGame?id=X` | Sub-game options (usually empty) |
| H2H | `/service-api/statisticfeed/api/v1/Game/h2h` | Head-to-head statistics (204 if N/A) |
| GameStatistics | `.../statisticfeed/api/v1/Game/statistics` | Match statistics (404 for minor leagues) |
| GameTimeline | `.../statisticfeed/api/v1/Game/timeline` | Match timeline events (404 for minor leagues) |
| Get1x2_VZip | `.../LiveFeed/Get1x2_VZip?id=X` | Market odds (406 auth-header rotation) |

**CLI:**
```bash
python -m src.sites.betb2b.cli.main compare-match --skin linebet --sport basketball --live
python -m src.sites.betb2b.cli.main compare-match --skin linebet --event-id 737759221 --live
python -m src.sites.betb2b.cli.main compare-match --skin linebet --sport basketball --live -v
```

**Known observations (2026-07-20 testing):**
- Women's Chinese basketball (linebet, allowed-country egress): statisticfeed APIs return 404 for statistics/timeline, 204 (empty) for H2H. NBA major league matches expected to return data.
- Get1x2_VZip consistently returns 406 (auth-header rotation) — markets from GetGameZip/E[]/AE[] paths.
- GetGameZip (live) reliably returns ~24KB+ data with scores, periods, markets. GetGameZip (line) for live events returns only ~100 bytes.
- **Period scores gap RESOLVED 2026-07-20:** `SC.PS[]` is now extracted via `_extract_period_scores()` in `rules.py` and populated into `Event.period_scores`.
- GetSubsOptionsForGame returns ~100 bytes — not useful.

**Output structure:** `data/telemetry/betb2b/match_comparison/<timestamp>_<skin>_<event>/` with `comparison_report.json`, screenshot, HTML, API response captures.


### BetB2B-Specific Rules

11. **Never chase the BetB2B auth-header contract in code.** The `x-dt`/`x-project-id` header rotates per session. DOM extraction is the stable path.
12. **Skins are YAML-only.** To add a bookmaker, create `skins/<name>.yaml` — no Python changes.
13. **Proxy is optional.** BetB2B sites geo-block per skin, but if your
    egress is already in an allowed country, the scraper runs fine in
    direct mode (no proxy). Set `BETB2B_PROXY_URL` / related env vars
    only when needed.
14. **The validate_live script is the e2e test.** Run `python -m src.sites.betb2b.scripts.validate_live --skin linebet`. Proxy env vars are optional — omit them if your egress is in an allowed country.

15. **H2H endpoint uses skin config params.** The `/statisticfeed/api/v1/Game/h2h` endpoint takes `ref={partner}`, `fcountry={country}`, `gr={gr}` from the skin YAML. Linebet uses `ref=189&fcountry=87&gr=650`; most other skins default to `ref=1&fcountry=87&gr=1`. See `docs/H2H_DISCOVERY.md`.

16. **H2H discovery requires a scheduled (pre-match) major league event.** Live/in-play matches do NOT pre-fetch H2H data. Use `/en/line/` (pre-match) not `/en/live/`. The endpoint fires at bootstrap, not on hover. See `src/sites/betb2b/scripts/discover_h2h.py`.

17. **The H2H `id` param is NOT the URL event ID.** It must be extracted from `GetGameZip` or `GetSubsOptionsForGame` response bodies. They are different numbers with no obvious relationship.

18. **Geo-restricted machines never load a site's pages without a proxy — fetch data only.** Betting sites
    country-block whole countries: a page request from a blocked connection is redirected to `/en/block`
    (HTTP 203), the guard records a `geo_block` against the machine, and (before the 2026-10 fix) the
    cooldown also stopped the direct feed runs, although the feeds are not country-gated. On a machine
    outside the allowed countries: **no browser, no page load, no hybrid-mode scrape, no profile warm-up,
    no probe/compare/discover scripts, no "just testing the site" — unless traffic goes through the
    allowed-country proxy (`BETB2B_PROXY_URL`).** The allowed path is feed fetching without a page:
    `scrape <skin> scheduled --sport basketball --direct`. Set `SCRAPAMOJA_GEO_RESTRICTED=1` in that
    machine's `.env`; the code then refuses the browser paths (`PageLoadsRefused`). A page-level country
    block seen without a proxy switches page loads off for that site automatically (`python -m src.security
    status` shows it; `python -m src.security clear <site>` lifts it). Do not clear it, unset the variable,
    or route around the refusal to make a run proceed; if a task needs a browser, say the machine cannot do
    it and name the allowed-country machine instead. Tests must not touch the real site from such a machine:
    use the offline fixtures. (set by user, 2026-10-04)

19. **Two-tier storage: the scraper stores, the engine filters/retains the cloud (ADR-6).** The scraper
    fetches and stores — local-first (local SQLite = the full archive: all odds history + all H2H) and
    mirrors everything up to the cloud with **no omission**. It does **not** apply usefulness filters
    (no "drop games without H2H", no `is_alternative` drop, no latest-odds collapse) and does **not**
    prune, cap or truncate the cloud. The scheduler's quota pass is observe-only + fail-loud by default:
    it reads the hosted size and logs an ERROR at the warn/over levels but deletes nothing
    (`BETB2B_CLOUD_RETENTION=1` restores the old self-pruning for single-tier / standalone use with no
    engine on the same store). The **engine** owns cloud retention of the scraped tables (its `sw retain`)
    and all usefulness filtering on read. Run production local-first + full mirror with
    `BETB2B_STORE_MODE=mirror DATABASE_URL=<neon> scripts/schedule.sh install`. Do not add scraper-side
    cloud pruning/filtering back without a new ADR. (set by user, 2026-10-16)

### Development Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
playwright install chromium
```

### Running Tests

```bash
# Unit tests (fast, no network)
pytest tests/unit/ -m "not integration"

# All tests
pytest tests/ -x

# BetB2B-specific tests — they live NEXT TO the code, not under tests/.
# (`pytest tests/ -k betb2b` collects none of them and errors out on
# pre-existing collection failures elsewhere in tests/.)
pytest src/sites/betb2b/tests/ --no-cov

# BetB2B live validation — direct mode is the default for KE-allowed skins (linebet)
# Direct mode (preferred when egress is in allowed_countries):
python -m src.sites.betb2b.scripts.validate_live --skin linebet

# Proxy mode (only for geo-blocked skins; bore.pub port rotates per session):
BETB2B_PROXY_URL=http://bore.pub:<port> \
BETB2B_PROXY_USER=<user> \
BETB2B_PROXY_PASS=<pass> \
BETB2B_PROXY_COUNTRY=KE \
BETB2B_PROXY_ID=proxy \
python -m src.sites.betb2b.scripts.validate_live --skin <blocked-skin>
```

### BetB2B CLI

```bash
# List available skins
python -m src.sites.betb2b.cli.main skins

# Print skin info + feed URLs
python -m src.sites.betb2b.cli.main info --skin linebet

# Scrape live events
python -m src.sites.betb2b.cli.main scrape --skin linebet --action list_live -v

# Probe connectivity (bootstrap only, no feed poll)
python -m src.sites.betb2b.cli.main probe --skin linebet
```

## Key Files Reference

| File | Purpose |
|------|---------|
| `src/sites/betb2b/config.py` | `BetB2BSkinConfig` dataclass — all per-skin customization |
| `src/sites/betb2b/scraper.py` | `BetB2BScraper` — the main scraper class |
| `src/sites/betb2b/client.py` | `BetB2BFeedClient` — httpx feed poller |
| `src/sites/betb2b/session.py` | `BetB2BSessionManager` — browser cookie-harvest bootstrap |
| `src/sites/betb2b/extraction/rules.py` | `BetB2BExtractionRules` — terse-key JSON → Event/Market/Selection |
| `src/sites/betb2b/extraction/dom.py` | DOM extraction fallback — reads rendered odds from page |
| `src/sites/betb2b/extraction/models.py` | `Event`, `Market`, `Selection`, `CapturedFeedResponse`, `BetB2BScrapeResult` |
| `src/sites/betb2b/extraction/match_detail.py` | 🆕 Match page extraction (JS injection, scoreboard/periods/stats) |
| `src/sites/betb2b/scripts/compare_match.py` | 🆕 UI vs API gap detection (comparison report generator) |
| `src/sites/betb2b/markets.py` | Market group/type lookup tables |
| `src/sites/betb2b/sports.py` | Sport ID → name mapping |
| `src/sites/betb2b/skins/` | Per-bookmaker YAML skin configs |
| `src/sites/betb2b/export/scorewise.py` | Event → scorewise-engine `PredictRequest` per scope + `post_ingest` |
| `src/sites/betb2b/store.py` | SQLite odds store (`persist_result`) — the `--db` target |
| `src/sites/betb2b/tests/` | The betb2b test suite (next to the code, NOT under `tests/`) |
| `src/sites/betb2b/scripts/validate_live.py` | E2E validation script |
| `src/sites/betb2b/scripts/discover_h2h.py` | H2H endpoint discovery script |
| `src/sites/betb2b/cli/main.py` | CLI entry point (includes `compare-match` subcommand) |
| `docs/H2H_DISCOVERY.md` | H2H endpoint full specification + integration guide |
| `src/network/proxy/` | ProxyManager, ProxyEndpoint, proxy verification |
| `src/network/session.py` | SessionHarvester, SessionPackage, SessionValidator |
| `src/telemetry/` | Full telemetry system (collectors, processors, storage, reporting) |
| `src/core/snapshot/` | Snapshot capture system (browser state, HTML, screenshots) |
| `tools/analyze_match_html.py` | 🛠 DOM analysis tool — discovers BetB2B CSS class names from captured HTML |
