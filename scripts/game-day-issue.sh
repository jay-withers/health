#!/usr/bin/env bash
# Opens an issue for the failover exercise due this quarter, unless one is open:
#   game-day-issue.sh [month 1-12]
set -euo pipefail

month="$((10#${1:-$(date -u +%m)}))"
runbook="docs/failover-runbook.md"
# A run by hand between quarters gets the next one due.
names=(March June September December)
name="${names[$(((month - 1) / 3))]}"

heading="$(sed -n "s/^### \($name: .*\)$/\1/p" "$(dirname "$0")/../$runbook")"
if [[ -z "$heading" ]]; then
  echo "error: $runbook has no exercise for $name" >&2
  exit 1
fi

if [[ -n "$(gh issue list --state open --search 'in:title "health game day"' --json number --jq '.[].number')" ]]; then
  echo "A game day issue is already open."
  exit 0
fi

anchor="$(tr '[:upper:] ' '[:lower:]-' <<<"$heading" | tr -cd 'a-z0-9\n-')"
body="@$OWNER The quarterly failover exercise is due: **${heading#*: }**.

Follow [the runbook](https://github.com/$OWNER/health/blob/main/$runbook#$anchor), add a line to its record, then close this."
gh issue create --title "health game day, $heading" --body "$body"
