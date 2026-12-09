#!/usr/bin/env bash
# Runs checkov once per terraform/environments/*.tfvars.
set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
tf_dir="$repo_root/terraform"

shopt -s nullglob
tfvars_files=("$tf_dir"/environments/*.tfvars)
shopt -u nullglob

if [ ${#tfvars_files[@]} -eq 0 ]; then
  echo "error: no tfvars files found in $tf_dir/environments" >&2
  exit 1
fi

# No --download-external-modules: there are none, and it costs ~15s.

status=0
for tfvars in "${tfvars_files[@]}"; do
  env=$(basename "$tfvars" .tfvars)
  echo "==> checkov ($env)"
  if ! checkov -d "$tf_dir" --var-file "$tfvars" --quiet --compact; then
    status=1
  fi
done

exit "$status"
