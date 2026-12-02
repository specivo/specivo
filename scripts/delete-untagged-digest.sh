#!/bin/sh
# Deletes an untagged release digest from GHCR, with the child manifests of its
# index (platform and attestation manifests) that no tag uses. Run by the
# cleanup-on-failure job of release.yml after a job following push-by-digest
# failed or was cancelled. Nothing is deleted that a tag points to, directly or
# as a child of a tagged index.
#
# Environment:
#   IMAGE_DIGEST         the release index digest, sha256:<64 hex> (required)
#   GH_TOKEN             a token with packages:write, the job's GITHUB_TOKEN (required)
#   GITHUB_ACTOR         the login for the registry login (set by Actions)
#   ORG, PACKAGE         package owner and container package (default specivo, specivo)
#   DRY_RUN              1 lists what would be deleted and deletes nothing
#   GITHUB_STEP_SUMMARY  where the summary is written (set by Actions)
set -eu

: "${IMAGE_DIGEST:?IMAGE_DIGEST is required}"
: "${GH_TOKEN:?GH_TOKEN is required}"
: "${GITHUB_ACTOR:?GITHUB_ACTOR is required}"
ORG=${ORG:-specivo}
PACKAGE=${PACKAGE:-specivo}
DRY_RUN=${DRY_RUN:-0}
SUMMARY=${GITHUB_STEP_SUMMARY:-/dev/null}
REF="ghcr.io/$ORG/$PACKAGE"
API="/orgs/$ORG/packages/container/$PACKAGE/versions"

say() {
    echo "$*"
    echo "$*" >> "$SUMMARY"
}

if ! printf '%s\n' "$IMAGE_DIGEST" | grep -Eq '^sha256:[0-9a-f]{64}$'; then
    echo "Not a sha256 digest: $IMAGE_DIGEST" >&2
    exit 1
fi

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

echo "### Cleanup of the release digest $IMAGE_DIGEST" >> "$SUMMARY"

printf '%s' "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin > /dev/null

# Every version of the package, paginated, as one JSON array. A version's name
# is its digest; its tags are in metadata.container.tags.
VERSIONS=$(gh api --paginate "$API?per_page=100" | jq -s '[.[][]]')

# Digests that a tag points to.
printf '%s\n' "$VERSIONS" \
    | jq -r '.[] | select((.metadata.container.tags // []) | length > 0) | .name' > "$WORK/tagged"

# Protected: every tagged digest, and every child manifest of a tagged index.
# A child that a tagged index uses is still in use, so it is kept as well.
cp "$WORK/tagged" "$WORK/protected"
while IFS= read -r D; do
    [ -n "$D" ] || continue
    docker buildx imagetools inspect "$REF@$D" --raw \
        | jq -r '.manifests[]?.digest' >> "$WORK/protected"
done < "$WORK/tagged"

# Candidates: the release digest and the children of its index.
printf '%s\n' "$IMAGE_DIGEST" > "$WORK/candidates"
docker buildx imagetools inspect "$REF@$IMAGE_DIGEST" --raw \
    | jq -r '.manifests[]?.digest' >> "$WORK/candidates"

DELETED=0
while IFS= read -r D; do
    [ -n "$D" ] || continue
    if grep -qx "$D" "$WORK/protected"; then
        say "Kept $D: a tag points to it, or a tagged index uses it."
        continue
    fi
    ID=$(printf '%s\n' "$VERSIONS" | jq -r --arg d "$D" '.[] | select(.name == $d) | .id')
    if [ -z "$ID" ]; then
        say "Skipped $D: no GHCR package version has that digest."
        continue
    fi
    if [ "$DRY_RUN" = 1 ]; then
        say "Would delete $D (GHCR version $ID)."
        continue
    fi
    gh api -X DELETE "$API/$ID" > /dev/null
    say "Deleted $D (GHCR version $ID)."
    DELETED=$((DELETED + 1))
done < "$WORK/candidates"

say "GHCR: $DELETED version(s) deleted. Docker Hub is not handled here (see the runbook, step 4)."
