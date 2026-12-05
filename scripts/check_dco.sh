#!/bin/sh
# Every commit reachable from HEAD but not from BASE (merge commits excepted) has a
# `Signed-off-by:` trailer.
#
#   scripts/check_dco.sh BASE HEAD
#
# The DCO workflow runs it on each pull request with the target branch (origin/<base ref>)
# as BASE and the pull request's head commit as HEAD, so commits the branch merged in from
# its target are not counted. Exits 1 and lists the commits without a sign-off (CONTRIBUTING.md
# says how to add it), 2 on bad arguments or a ref git does not know.
set -eu

if [ "$#" -ne 2 ]; then
    echo "usage: $0 BASE HEAD" >&2
    exit 2
fi
base=$1
head=$2

for ref in "$base" "$head"; do
    if ! git rev-parse --verify --quiet "$ref^{commit}" >/dev/null; then
        echo "dco: unknown commit or ref: $ref" >&2
        exit 2
    fi
done

# An assignment, so that a failing git stops the script under set -e.
commits=$(git rev-list --no-merges "$head" --not "$base")

missing=0
checked=0
for commit in $commits; do
    checked=$((checked + 1))
    # The trailers of the message, as git parses them: a sign-off in the body text does not count.
    if ! git log -1 --format='%(trailers:key=Signed-off-by,valueonly)' "$commit" | grep -q '[^[:space:]]'; then
        echo "not signed off: $(git log -1 --format='%h %s' "$commit")"
        missing=$((missing + 1))
    fi
done

if [ "$missing" -gt 0 ]; then
    echo "$missing of $checked commit(s) lack a Signed-off-by line. Sign them with" \
        "'git rebase --signoff $base' and push again (see CONTRIBUTING.md)." >&2
    exit 1
fi
echo "dco: all $checked commit(s) signed off"
