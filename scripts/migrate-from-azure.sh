#!/usr/bin/env bash
# One-shot: copy the training log, the chat and the secrets from Azure to Google Cloud.
# Needs `az login` and `gcloud auth login`; run it before the first release is deployed
# to Cloud Run, or the app starts an empty log. Safe to re-run: it replaces something
# that differs only when named with --overwrite.
#
# Values are held in shell variables and piped, so none lands on disk or on a command
# line, and a download that fails part-way uploads nothing.
set -euo pipefail

vault=kv-gymlog-dev
account=stgymlogdev
container=state
project=jaywithers-health-dev
bucket=gs://jaywithers-health-dev-log/

secrets=(
  APP-PASSCODE
  BACKUP-AGE-DRILL-KEY
  DEEPSEEK-API-KEY
  GARMIN-EMAIL
  GARMIN-PASSWORD
  INSIGHT-EMAIL-TO
  R2-ACCESS-KEY-ID
  R2-SECRET-ACCESS-KEY
  RESEND-API-KEY
)

usage() {
  echo "usage: $0 [--overwrite <name>]..." >&2
  echo "names: gymlog.json chat.json ${secrets[*]}" >&2
  exit 2
}

overwrite=" "
while (($#)); do
  [[ "$1" == --overwrite && $# -ge 2 ]] || usage
  [[ " gymlog.json chat.json ${secrets[*]} " == *" $2 "* && "$2" != *" "* && -n "$2" ]] || usage
  overwrite+="$2 "
  shift 2
done

die() {
  echo "error: $*" >&2
  exit 1
}

overwriting() {
  [[ "$overwrite" == *" $1 "* ]]
}

blob() {
  az storage blob "$1" --account-name "$account" --container-name "$container" \
    --name "$2" --auth-mode login "${@:3}"
}

# `printf x` keeps the trailing newlines that $(...) would strip.
copy_blob() {
  local name="$1" data existing copied
  local url="$bucket$name"
  data="$(blob download "$name" --file /dev/stdout --no-progress --max-connections 1 -o none && printf x)"
  # A failed read can't be told from an absent object, so the upload is create-only.
  if existing="$(gcloud storage cat "$url" 2>/dev/null && printf x)"; then
    if [[ "$existing" == "$data" ]]; then
      echo "$name: already copied"
      return
    fi
    overwriting "$name" || die "$url differs from Azure's. If Cloud Run has been used, overwriting it loses everything logged there since. If Azure's is still the one to keep, re-run with --overwrite $name."
    printf %s "${data%x}" | gcloud storage cp - "$url"
  else
    printf %s "${data%x}" | gcloud storage cp - "$url" --if-generation-match=0
  fi
  copied="$(gcloud storage cat "$url" && printf x)"
  [[ "$copied" == "$data" ]] || die "$url does not match Azure's after the copy"
  echo "$name: copied and verified"
}

copy_secret() {
  local name="$1" value existing versions
  value="$(az keyvault secret show --vault-name "$vault" --name "$name" -o json | jq -j .value && printf x)"
  value="${value%x}"
  versions="$(gcloud secrets versions list "$name" --project "$project" --filter=state=ENABLED --limit=1 --format='value(name)')"
  if [[ -n "$versions" ]]; then
    existing="$(gcloud secrets versions access latest --secret "$name" --project "$project" && printf x)"
    if [[ "${existing%x}" == "$value" ]]; then
      echo "$name: already copied"
      return
    fi
    overwriting "$name" || die "$name already has a different value. If Key Vault's is the one to keep, re-run with --overwrite $name."
  fi
  printf %s "$value" | gcloud secrets versions add "$name" --project "$project" --data-file=-
  echo "$name: copied"
}

# The log first: without it there is nothing to move to. The Garmin session stays,
# as the next sync logs in afresh.
[[ "$(blob exists gymlog.json --query exists -o tsv)" == true ]] || die "no gymlog.json in $account/$container"
copy_blob gymlog.json
chat="$(blob exists chat.json --query exists -o tsv)"
if [[ "$chat" == true ]]; then
  copy_blob chat.json
fi

held="$(az keyvault secret list --vault-name "$vault" --query '[].name' -o tsv)"
missing=()
for name in "${secrets[@]}"; do
  if grep -qFx "$name" <<<"$held"; then
    copy_secret "$name"
  else
    missing+=("$name")
  fi
done

((${#missing[@]} == 0)) || die "not in $vault, so set these by hand (see \`make secrets\`): ${missing[*]}"
echo "done: now run cd-publish with the release tag"
