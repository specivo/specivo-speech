#!/usr/bin/env bash
# Checks that a file is a CycloneDX JSON SBOM: the bomFormat and specVersion fields, a
# serialNumber or metadata, and a components list (non-empty). Exits 1 with a message
# otherwise. Used by .github/workflows/release.yml on every SBOM before it is signed.
#
# Usage: check_sbom.sh FILE

set -euo pipefail

file="${1:?usage: check_sbom.sh FILE}"

if ! jq -e '
  .bomFormat == "CycloneDX"
  and (.specVersion | type == "string" and length > 0)
  and (.metadata | type == "object")
  and (.components | type == "array" and length > 0)
' "$file" > /dev/null; then
  echo "Not a valid CycloneDX SBOM with components: $file" >&2
  exit 1
fi

echo "CycloneDX $(jq -r .specVersion "$file"): $(jq '.components | length' "$file") components in $file"
