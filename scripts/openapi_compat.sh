#!/usr/bin/env bash
# Checks that /v1 only grew since the last release: compares schemas/openapi-v1.json in
# the working tree with the one at the base tag. Used by `make openapi-compat` (and so by
# `make lint`) and by the ci.yml job openapi-compat, so both run the same checks.
#
#   1. `oasdiff breaking --fail-on ERR`: the changes oasdiff rates as breaking;
#   2. the removal scan: any removal in the `paths` part of `oasdiff diff -f json`.
#      `breaking` rates removing an optional response property as informational only,
#      so this second step is needed.
#
# The base tag is the last v[0-9]* tag reachable from HEAD^ (HEAD^ so that a release
# tag's own commit is compared with the tag before it), unless --base names one. No
# earlier tag, or a tag without the document, skips the check (exit 0); a --base tag
# without the document is an error (exit 2).
#
# Without --ci a missing oasdiff or jq skips the check (exit 0) and another oasdiff
# version than the pinned one (scripts/oasdiff.pin) gives a warning. With --ci both fail.
#
# Usage: openapi_compat.sh [--ci] [--base TAG]
# Environment: OASDIFF, the oasdiff command (default: oasdiff on PATH).

set -euo pipefail

doc="schemas/openapi-v1.json"
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/oasdiff.pin
. "$here/oasdiff.pin"
oasdiff="${OASDIFF:-oasdiff}"
cd "$here/.."
ci=false
base_tag=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ci) ci=true; shift ;;
    --base)
      if [[ $# -lt 2 || -z "$2" ]]; then
        echo "openapi-compat: --base needs a tag" >&2
        exit 2
      fi
      base_tag="$2"; shift 2 ;;
    *) echo "openapi-compat: unknown argument '$1'" >&2; exit 2 ;;
  esac
done

say() { echo "openapi-compat: $*"; }

# A missing tool: an error in CI, a skip on a developer machine.
missing() {
  if [[ "$ci" == true ]]; then
    say "$1 is not installed." >&2
    exit 1
  fi
  say "skipped: $1 is not installed (see docs/development/security-scanning.md; oasdiff $OASDIFF_VERSION is pinned)."
  exit 0
}

if [[ -n "$base_tag" ]]; then
  # A tag named on purpose must exist and hold the document.
  if ! git cat-file -e "$base_tag:$doc" 2>/dev/null; then
    say "$base_tag has no $doc (or is not a tag here)." >&2
    exit 2
  fi
else
  base_tag="$(git describe --tags --abbrev=0 --match 'v[0-9]*' HEAD^ 2>/dev/null || true)"
  if [[ -z "$base_tag" ]] || ! git cat-file -e "$base_tag:$doc" 2>/dev/null; then
    say "skipped: no earlier release tag with $doc."
    exit 0
  fi
fi

command -v "$oasdiff" >/dev/null 2>&1 || missing oasdiff
command -v jq >/dev/null 2>&1 || missing jq

installed="$("$oasdiff" --version 2>/dev/null | awk '{print $NF}' || true)"
if [[ "$installed" != "$OASDIFF_VERSION" ]]; then
  if [[ "$ci" == true ]]; then
    say "oasdiff ${installed:-?} found, $OASDIFF_VERSION is pinned." >&2
    exit 1
  fi
  say "warning: oasdiff ${installed:-?} found, $OASDIFF_VERSION is pinned; results can differ from CI." >&2
fi

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
base="$work/openapi-v1@$base_tag.json"
git show "$base_tag:$doc" > "$base"

say "comparing $doc with $base_tag"
"$oasdiff" breaking "$base" "$doc" --fail-on ERR

"$oasdiff" diff "$base" "$doc" -f json > "$work/diff.json"
# Scans the paths part only (the wire contract: operations, parameters, responses,
# request and response properties, enum values). Entries removed from a "required" list
# are compatible and skipped. Parameters are grouped by location in the diff
# ({"query": [...]}), hence the inner flattening.
removals='def rem: if type == "object" then (to_entries[] | if .key == "required" then empty elif .key == "deleted" then (if (.value | type) == "object" then .value[][] else .value[] end) else (.value | rem) end) else empty end; [.paths | rem]'
if [[ "$(jq -c "$removals | length" "$work/diff.json")" != "0" ]]; then
  say "removals in /v1 since $base_tag:" >&2
  jq -r "$removals | .[]" "$work/diff.json" >&2
  exit 1
fi
say "no breaking changes and no removals in /v1 since $base_tag."
