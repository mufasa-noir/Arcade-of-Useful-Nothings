#!/usr/bin/env bash
# Install (or update) a twice-daily cron job for jobwatch. Safe to re-run: it replaces its own entry.
#
#   ./install-cron.sh                              # 08:00 and 18:00, saves into ~/job-leads
#   ./install-cron.sh --hours 7,19                 # pick the two hours (24h clock, machine's local time)
#   ./install-cron.sh --out-dir /data/leads        # pick the folder
#   ./install-cron.sh --python ~/venvs/jw/bin/python   # use the python that has the dependencies
#   ./install-cron.sh --no-triage                  # schedule jobwatch only
#   ./install-cron.sh --dry-run                    # print the cron line, change nothing
#   ./install-cron.sh --remove                     # delete the entry
#
# Each run does: jobwatch (new leads -> OUT_DIR/jobs_<timestamp>.md), then triage straight after it
# (-> OUT_DIR/triage/: apply-today.md, tracker.csv, history/, cache/, triage.log).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HOURS="8,18"
OUT_DIR="$HOME/job-leads"
PY="$(command -v python3 || true)"
DRY=0
REMOVE=0
TRIAGE=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --hours)   HOURS="$2"; shift 2 ;;
    --out-dir) OUT_DIR="${2/#\~/$HOME}"; shift 2 ;;
    --python)  PY="${2/#\~/$HOME}"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --remove)  REMOVE=1; shift ;;
    --no-triage) TRIAGE=0; shift ;;
    -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

TAG="# jobwatch (managed by install-cron.sh)"
JW="\"${PY}\" \"${HERE}/jobwatch.py\" -c \"${HERE}/config.yaml\" --out-dir \"${OUT_DIR}\" >> \"${OUT_DIR}/jobwatch.log\" 2>&1"
TR="\"${PY}\" \"${HERE}/triage.py\" --input-dir \"${OUT_DIR}\" >> \"${OUT_DIR}/triage/triage.log\" 2>&1"
# ";" not "&&": triage still runs (carry-over queue, follow-ups) if jobwatch fails
if [[ $TRIAGE -eq 1 ]]; then
  LINE="0 ${HOURS} * * * mkdir -p \"${OUT_DIR}/triage\"; ${JW}; ${TR}"
else
  LINE="0 ${HOURS} * * * ${JW}"
fi

if [[ $REMOVE -eq 0 ]]; then
  [[ -n "$PY" && -x "$PY" ]] || { echo "python not found; pass --python /path/to/python" >&2; exit 1; }
  [[ "$HOURS" =~ ^[0-9]{1,2}(,[0-9]{1,2})*$ ]] || { echo "--hours must look like 8,18" >&2; exit 1; }
  "$PY" -c "import feedparser, requests, yaml, bs4, dateutil" 2>/dev/null \
    || echo "warning: $PY is missing dependencies (pip install -r requirements.txt)" >&2
fi

if [[ $DRY -eq 1 ]]; then
  [[ $REMOVE -eq 1 ]] && echo "would remove the jobwatch cron entry" || { echo "$TAG"; echo "$LINE"; }
  exit 0
fi

command -v crontab >/dev/null || { echo "crontab not found (on Windows use Task Scheduler, see README notes)" >&2; exit 1; }

# keep every other cron entry; drop any previous jobwatch one
others="$(crontab -l 2>/dev/null | grep -v -F "$TAG" | grep -v -F "${HERE}/jobwatch.py" || true)"

if [[ $REMOVE -eq 1 ]]; then
  printf '%s\n' "$others" | sed '/^$/d' | crontab -
  echo "removed jobwatch cron entry"
  exit 0
fi

mkdir -p "$OUT_DIR/triage"
{ [[ -n "$others" ]] && printf '%s\n' "$others"; printf '%s\n%s\n' "$TAG" "$LINE"; } | crontab -
echo "installed:"
echo "  $LINE"
echo "new leads -> ${OUT_DIR}/jobs_<timestamp>.md   log -> ${OUT_DIR}/jobwatch.log"
[[ $TRIAGE -eq 1 ]] && echo "triage     -> ${OUT_DIR}/triage/apply-today.md (+ tracker.csv, history/)   log -> ${OUT_DIR}/triage/triage.log"
echo "machine time zone is: $(date +%Z) (cron uses this)"
