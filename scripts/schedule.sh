#!/usr/bin/env bash
# Install / remove / show the betb2b background jobs (macOS launchd). Three independent jobs:
#   com.scrapamoja.scrape   every 6 h : `scrape <skin> scheduled --sport <sport> --direct` (odds +
#                                        sub-games for new games, then the results/period/statistics/H2H
#                                        backfill passes — the full, heavy pass)
#   com.scrapamoja.odds     every 30 min: `scrape <skin> scheduled --direct --no-subgames --no-results
#                                        --skip-processed <ODDS_SKIP>` — a cheap main-market re-poll of
#                                        every UPCOMING event whose odds are older than ODDS_SKIP, so
#                                        `odds_snapshots` accumulates a line-movement TIME-SERIES per
#                                        event (early listing → kickoff) instead of a single capture.
#                                        1 GetGameZip/event, no sub-games, no backfill; stops at tip
#                                        (started events are skipped). See the engine handoff
#                                        HANDOFF-scrapamoja-early-odds-cadence.md (B-2026-10-11-2).
#   com.scrapamoja.results  every 30 min: `results <skin> --auto` (final scores of finished games only;
#                                        no odds scrape — cheap, uncapped, see `results --help`)
#   com.scrapamoja.live     every 5 min : `results <skin> --live` — scrape the live board, record each
#                                        live match's score, then promote the last-seen live score to a
#                                        final result for finished matches statisticfeed never resolves
#                                        (minor leagues: France National 1, China D-League, G-League, …).
#                                        Those scores are ONLY ever on the live board, so a game must be
#                                        seen live before it drops off; the short cadence is what catches
#                                        it. The promoted score is the last one seen live — tune LIVE_EVERY
#                                        down for a tighter (closer-to-buzzer) final.
# All four are direct mode (data fetching only, no page loads), so they are allowed on a geo-restricted
# machine; none uses --ingest (the engine reads Neon itself). The Mac must be awake and you must be
# logged in for launchd jobs to fire.
#
#   scripts/schedule.sh install | uninstall | show
#   scripts/schedule.sh scrape | odds | results   one run now, in the foreground
#   scripts/schedule.sh event <id>            results for just that stored match, now
#
# Overrides (environment, at install time): SCRAPE_SKIN (default betwinner), SCRAPE_SPORT (basketball),
# SCRAPE_EVERY (21600 s), ODDS_EVERY (1800 s), ODDS_SKIP (1500 s), RESULTS_EVERY (1800 s),
# LIVE_EVERY (300 s), SCRAPE_TIMEOUT (3600 s). Keep ODDS_SKIP a little below ODDS_EVERY so every cycle re-polls
# (an event scraped last cycle is just over ODDS_SKIP old when the next cycle fires).
#
# Storage — ZERO config for the normal case. Just run `scripts/schedule.sh install`:
# the jobs carry no DB env of their own, so the CLI loads DATABASE_URL from
# src/sites/betb2b/.env (load_dotenv, override=False) → `auto` mode → the shared local
# Postgres. One command, one source of truth (.env); rotate the URL there, no reinstall.
#
# Override only to depart from that (validated at install — a bad combo is refused, not
# silently installed, since it breaks every scheduled run — see B-2026-12-10-1):
#     BETB2B_STORE_MODE   auto|local|mirror|remote  (default: unset → auto)
#     BETB2B_DB_PATH      local SQLite file          (REQUIRED when STORE_MODE=mirror)
#     DATABASE_URL        hosted store URL           (default: unset → from .env)
# Two-tier/mirror (ADR-5), local-first + push to the cloud the engine reads:
#     BETB2B_STORE_MODE=mirror BETB2B_DB_PATH=data/betb2b/odds.db DATABASE_URL=<neon-url> \
#         scripts/schedule.sh install
# Only non-empty overrides are written into the plist — an EMPTY key would override .env and
# silently misroute writes (that is exactly the 2026-12-09 mirror+empty-path outage). No secret
# lives in this tracked script; any DATABASE_URL override is expanded into the per-user plist
# under ~/Library/LaunchAgents (not tracked).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LA="$HOME/Library/LaunchAgents"
LOG="$HOME/Library/Logs/scrapamoja-scrape.log"
SKIN="${SCRAPE_SKIN:-betwinner}"
SPORT="${SCRAPE_SPORT:-basketball}"
EVERY="${SCRAPE_EVERY:-21600}"
ODDS_EVERY="${ODDS_EVERY:-1800}"
ODDS_SKIP="${ODDS_SKIP:-1500}"
RESULTS_EVERY="${RESULTS_EVERY:-1800}"
LIVE_EVERY="${LIVE_EVERY:-300}"
TIMEOUT="${SCRAPE_TIMEOUT:-3600}"
# DB config is OPTIONAL (see header). Only non-empty values reach the plist; an empty key
# would override the CLI's .env load and silently misroute writes (B-2026-12-10-1).
STORE_MODE="${BETB2B_STORE_MODE:-}"
DB_PATH_VAL="${BETB2B_DB_PATH:-}"
DATABASE_URL_VAL="${DATABASE_URL:-}"
PY="$ROOT/.venv/bin/python"
ENV_FILE="$ROOT/src/sites/betb2b/.env"

# DATABASE_URL as the installed jobs will resolve it: an explicit override wins, else the
# CLI reads it from .env. Used only for the install-time preflight check; never printed.
resolved_db_url() {
  if [ -n "$DATABASE_URL_VAL" ]; then printf '%s' "$DATABASE_URL_VAL"; return 0; fi
  [ -f "$ENV_FILE" ] || return 0
  sed -n 's/^[[:space:]]*DATABASE_URL=//p' "$ENV_FILE" | tail -n1
}

results() {
  cd "$ROOT"
  echo "=== $(date -u +%FT%TZ) results $SKIN $* start"
  local rc=0
  "$PY" -m src.sites.betb2b.cli results "$SKIN" --sport "$SPORT" "$@" || rc=$?
  echo "=== $(date -u +%FT%TZ) results $SKIN done rc=$rc"
  return $rc
}

scrape() {
  cd "$ROOT"
  echo "=== $(date -u +%FT%TZ) scrape $SKIN $SPORT start"
  local rc=0
  "$PY" -m src.sites.betb2b.cli scrape "$SKIN" scheduled --sport "$SPORT" --direct --timeout "$TIMEOUT" || rc=$?
  echo "=== $(date -u +%FT%TZ) scrape $SKIN $SPORT done rc=$rc"
  return $rc
}

# Cheap main-market re-poll of upcoming events, so odds_snapshots builds a line-movement
# time-series (early listing → kickoff) rather than one capture. No sub-games, no results/
# H2H/stats backfill; --skip-processed re-polls only events whose odds are older than
# ODDS_SKIP, and the scraper skips events that have already started.
odds() {
  cd "$ROOT"
  echo "=== $(date -u +%FT%TZ) odds $SKIN $SPORT start"
  local rc=0
  "$PY" -m src.sites.betb2b.cli scrape "$SKIN" scheduled --sport "$SPORT" --direct \
    --no-subgames --no-results --skip-processed "$ODDS_SKIP" --timeout "$TIMEOUT" || rc=$?
  echo "=== $(date -u +%FT%TZ) odds $SKIN $SPORT done rc=$rc"
  return $rc
}

# Scrape the live board, record live scores, and promote finished minor-league games'
# last-seen live score to a final result (statisticfeed never resolves those leagues).
live() {
  cd "$ROOT"
  echo "=== $(date -u +%FT%TZ) live $SKIN $SPORT start"
  local rc=0
  "$PY" -m src.sites.betb2b.cli results "$SKIN" --sport "$SPORT" --live || rc=$?
  echo "=== $(date -u +%FT%TZ) live $SKIN $SPORT done rc=$rc"
  return $rc
}

plist() { echo "$LA/com.scrapamoja.$1.plist"; }
install_job() {   # name interval-seconds
  local envxtra=""   # optional DB keys — only when set, so an empty one never overrides .env
  if [ -n "$STORE_MODE" ]; then envxtra+="    <key>BETB2B_STORE_MODE</key><string>$STORE_MODE</string>"$'\n'; fi
  if [ -n "$DB_PATH_VAL" ]; then envxtra+="    <key>BETB2B_DB_PATH</key><string>$DB_PATH_VAL</string>"$'\n'; fi
  if [ -n "$DATABASE_URL_VAL" ]; then envxtra+="    <key>DATABASE_URL</key><string>$DATABASE_URL_VAL</string>"$'\n'; fi
  cat > "$(plist "$1")" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.scrapamoja.$1</string>
  <key>ProgramArguments</key><array><string>$ROOT/scripts/schedule.sh</string><string>$1</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>SCRAPE_SKIN</key><string>$SKIN</string>
    <key>SCRAPE_SPORT</key><string>$SPORT</string>
    <key>SCRAPE_TIMEOUT</key><string>$TIMEOUT</string>
    <key>ODDS_SKIP</key><string>$ODDS_SKIP</string>
${envxtra}  </dict>
  <key>StartInterval</key><integer>$2</integer>
  <key>RunAtLoad</key><false/>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
PL
  launchctl bootout "gui/$(id -u)/com.scrapamoja.$1" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$(plist "$1")"
  echo "installed: $1 ($SKIN) every $(($2/60)) min"
}

case "${1:-show}" in
  install)
    [ -x "$PY" ] || { echo "no virtualenv at $PY"; exit 1; }
    # Preflight: refuse a DB config that would break every scheduled run (B-2026-12-10-1).
    if [ -n "$STORE_MODE" ]; then
      case "$STORE_MODE" in
        auto|local|mirror|remote) : ;;
        *) echo "ERROR: BETB2B_STORE_MODE='$STORE_MODE' invalid — one of: auto local mirror remote"; exit 1 ;;
      esac
    fi
    if [ "$STORE_MODE" = "mirror" ] && [ -z "$DB_PATH_VAL" ]; then
      echo "ERROR: BETB2B_STORE_MODE=mirror needs BETB2B_DB_PATH (the local SQLite mirror file)."
      echo "       Set it, or drop STORE_MODE for auto mode (writes to DATABASE_URL from .env)."
      exit 1
    fi
    if [ "$STORE_MODE" = "remote" ] && [ -z "$(resolved_db_url)" ]; then
      echo "ERROR: BETB2B_STORE_MODE=remote needs DATABASE_URL (none passed, none in $ENV_FILE)."
      exit 1
    fi
    if [ -z "$STORE_MODE" ] || [ "$STORE_MODE" = "auto" ]; then
      if [ -z "$(resolved_db_url)" ]; then
        echo "WARNING: no DATABASE_URL (environment or $ENV_FILE) — jobs will write a local"
        echo "         SQLite file nobody replays, not Postgres. Set it in .env to fix."
      elif [ -n "$DATABASE_URL_VAL" ]; then
        echo "db: auto mode → DATABASE_URL from the environment"
      else
        echo "db: auto mode → DATABASE_URL from $ENV_FILE"
      fi
    fi
    mkdir -p "$LA" "$HOME/Library/Logs"
    # the single job of the first version (label com.scrapamoja.betb2b) is replaced by the two below
    launchctl bootout "gui/$(id -u)/com.scrapamoja.betb2b" 2>/dev/null || true
    rm -f "$LA/com.scrapamoja.betb2b.plist"
    install_job scrape "$EVERY"
    install_job odds "$ODDS_EVERY"
    install_job results "$RESULTS_EVERY"
    install_job live "$LIVE_EVERY"
    echo "log: $LOG" ;;
  uninstall)
    for j in scrape odds results live betb2b; do
      launchctl bootout "gui/$(id -u)/com.scrapamoja.$j" 2>/dev/null || true; rm -f "$(plist "$j")"
    done
    echo "uninstalled the scraper jobs" ;;
  scrape) scrape ;;
  odds) odds ;;
  results) results --auto ;;
  live) live ;;
  event) results --event "${2:?usage: scripts/schedule.sh event <id>}" ;;
  show)
    for j in scrape odds results live; do
      [ -f "$(plist "$j")" ] && echo "installed: $j" || echo "not installed: $j"
      launchctl print "gui/$(id -u)/com.scrapamoja.$j" 2>/dev/null | grep -E "state =|run interval|last exit" || true
    done
    echo "log: $LOG" ;;
  *) echo "usage: scripts/schedule.sh install|uninstall|show|scrape|odds|results|live|event <id>"; exit 2 ;;
esac
