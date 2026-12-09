#!/usr/bin/env bash
# Each locals/variable/output/data/terraform/provider block must live in a file
# named for it, or a topic variant such as outputs.network.tf. tflint's own
# rule allows no topic variants, so this replaces it.
set -euo pipefail

violations=0

check_block() {
  local file=$1 keyword=$2 pattern=$3
  local base
  base=$(basename "$file")
  if [[ ! "$base" =~ ^${keyword}(\..+)?\.tf$ ]] && grep -qE "$pattern" "$file"; then
    echo "error: ${keyword%s} block found in $file — move it to ${keyword}.tf (or ${keyword}.<topic>.tf)" >&2
    violations=1
  fi
}

while IFS= read -r -d '' file; do
  check_block "$file" locals '^locals[[:space:]]*\{'
  check_block "$file" variables '^variable[[:space:]]+"[^"]+"[[:space:]]*\{'
  check_block "$file" outputs '^output[[:space:]]+"[^"]+"[[:space:]]*\{'
  check_block "$file" data '^data[[:space:]]+"[^"]+"[[:space:]]+"[^"]+"[[:space:]]*\{'
  check_block "$file" versions '^terraform[[:space:]]*\{'
  check_block "$file" versions '^provider[[:space:]]+"[^"]+"[[:space:]]*\{'
done < <(find . -type d -name '.?*' -prune -o -type f -name '*.tf' -print0)

exit "$violations"
