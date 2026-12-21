#!/usr/bin/env bash
# Create a release once; on reruns leave its ID, notes and unrelated assets intact.
set -euo pipefail
: "${GITHUB_REF_NAME:?missing tag}" "${GITHUB_REPOSITORY:?missing repository}"
if [[ $# -ne 2 || ! -f "$1" || ! -f "$2" ]]; then
    echo 'Expected the Windows ZIP and the agent JAR.' >&2
    exit 1
fi

# Exact, paginated lookup. A failed API call must not be mistaken for an absent release.
release_tags=$(gh api --method GET --paginate "repos/${GITHUB_REPOSITORY}/releases" \
    -F per_page=100 --jq '.[].tag_name')
if grep -Fxq -- "$GITHUB_REF_NAME" <<< "$release_tags"; then
    gh release upload "$GITHUB_REF_NAME" --repo "$GITHUB_REPOSITORY" --clobber "$@"
else
    gh release create "$GITHUB_REF_NAME" --repo "$GITHUB_REPOSITORY" \
        --title "MinecraftProxy ${GITHUB_REF_NAME}" --generate-notes --verify-tag "$@"
fi
