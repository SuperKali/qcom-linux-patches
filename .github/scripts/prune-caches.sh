#!/usr/bin/env bash
# Keep the newest actions cache per key prefix (the key without its trailing -<run id>), delete legacy keys.
set -euo pipefail
repo=${GITHUB_REPOSITORY:?}

entries=$(gh api --paginate "repos/$repo/actions/caches?per_page=100&sort=created_at&direction=desc" \
  --jq '.actions_caches[] | [.id, .ref, .key] | @tsv')

doomed=$(awk -F'\t' '
  $3 ~ /^kernel-/ || $3 ~ /^ai-usage-[0-9]+(-|$)/ { print $1 "\t" $3 "\tlegacy"; next }
  $3 ~ /^(track|ai-usage)-[a-z].*-[0-9]+$/ {
    p = $2 " " $3; sub(/-[0-9]+$/, "", p)
    if (seen[p]++) print $1 "\t" $3 "\tolder"
  }' <<<"$entries")

[ -n "$doomed" ] || { echo "Nothing to prune."; exit 0; }
while IFS=$'\t' read -r id key why; do
  if gh api -X DELETE "repos/$repo/actions/caches/$id" >/dev/null; then
    echo "Deleted $key ($why)"
  else
    echo "::warning title=Cache prune::could not delete $key"
  fi
done <<<"$doomed"
