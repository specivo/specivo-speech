#!/usr/bin/env bash
# Accepts a release tag only when it is vX.Y.Z or vX.Y.Z-suffix and X.Y.Z is the version
# in pyproject.toml. Prints version= and prerelease= lines for $GITHUB_OUTPUT; exits 1
# with a message on stderr otherwise. Used by .github/workflows/release.yml before any
# build starts.
#
# Usage: check_release_tag.sh TAG [PYPROJECT]

set -euo pipefail

tag="${1:-}"
pyproject="${2:-pyproject.toml}"

pattern='^v([0-9]+\.[0-9]+\.[0-9]+)(-[0-9A-Za-z]+(\.[0-9A-Za-z]+)*)?$'
if [[ ! "$tag" =~ $pattern ]]; then
  echo "Refusing tag '$tag': release tags are vX.Y.Z or vX.Y.Z-suffix." >&2
  exit 1
fi
tag_version="${BASH_REMATCH[1]}"
suffix="${BASH_REMATCH[2]}"

if [[ ! -f "$pyproject" ]]; then
  echo "No $pyproject to read the package version from." >&2
  exit 1
fi
project_version="$(python3 -c 'import sys, tomllib
with open(sys.argv[1], "rb") as f:
    print(tomllib.load(f)["project"]["version"])' "$pyproject")"

if [[ "$tag_version" != "$project_version" ]]; then
  echo "Refusing tag '$tag': $pyproject says version $project_version, the tag says $tag_version." >&2
  exit 1
fi

echo "version=$tag_version"
if [[ -n "$suffix" ]]; then
  echo "prerelease=true"
else
  echo "prerelease=false"
fi
