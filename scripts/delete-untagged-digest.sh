#!/usr/bin/env bash
# Deletes an untagged release digest from GHCR, with the child manifests of its
# index (platform and attestation manifests) that no tag uses. Run by the
# cleanup-on-failure job of release.yml after a job following push-by-digest
# failed or was cancelled.
#
# Fails closed: every listing and manifest is checked (exit status, JSON shape,
# and that the manifest bytes hash to their digest) before anything is deleted.
# If any read fails or looks wrong, the script stops with a summary and deletes
# nothing. Deletes start only once the complete protected set is known.
#
# Environment:
#   IMAGE_DIGEST         the release index digest, sha256:<64 hex> (required)
#   GH_TOKEN             a token with packages:write, the job's GITHUB_TOKEN (required)
#   GITHUB_ACTOR         the login for the registry login (set by Actions)
#   ORG, PACKAGE         package owner and container package (default specivo, specivo)
#   DRY_RUN              1 lists what would be deleted and deletes nothing
#   GITHUB_STEP_SUMMARY  where the summary is written (set by Actions)
set -euo pipefail

: "${IMAGE_DIGEST:?IMAGE_DIGEST is required}"
: "${GH_TOKEN:?GH_TOKEN is required}"
: "${GITHUB_ACTOR:?GITHUB_ACTOR is required}"
ORG=${ORG:-specivo}
PACKAGE=${PACKAGE:-specivo}
DRY_RUN=${DRY_RUN:-0}
SUMMARY=${GITHUB_STEP_SUMMARY:-/dev/null}
REF="ghcr.io/$ORG/$PACKAGE"
API="/orgs/$ORG/packages/container/$PACKAGE/versions"
DIGEST_RE='^sha256:[0-9a-f]{64}$'

say() {
    echo "$*"
    echo "$*" >> "$SUMMARY"
}

# Stops before any delete. The summary says so, so nobody reads a partial run as done.
die() {
    echo "::error title=Release cleanup::$*"
    say "Aborted, nothing was deleted: $*"
    exit 1
}

# Exit status 0 (true) or 1 (false) from a jq test. Any other status is a parse
# or runtime error, which stops the run rather than reading as "no".
jq_test() {
    local rc=0
    jq -e "$2" "$1" > /dev/null 2>&1 || rc=$?
    if [ "$rc" -ne 0 ] && [ "$rc" -ne 1 ]; then
        die "could not read $1 as JSON (jq exit $rc)."
    fi
    return "$rc"
}

# Exit status 0 when the file holds the line, 1 when it does not. Any other
# grep status is an error and stops the run.
in_file() {
    local rc=0
    grep -qxF -- "$1" "$2" || rc=$?
    if [ "$rc" -gt 1 ]; then
        die "could not read $2 (grep exit $rc)."
    fi
    return "$rc"
}

sha256_of() {
    if command -v sha256sum > /dev/null 2>&1; then
        sha256sum "$1" | cut -d' ' -f1
    else
        shasum -a 256 "$1" | cut -d' ' -f1
    fi
}

# Fetches the raw manifest of a digest into $2. Dies unless the bytes hash to the
# digest and parse as a JSON object.
fetch_manifest() {
    local digest=$1 file=$2
    if ! docker buildx imagetools inspect "$REF@$digest" --raw > "$file" 2> /dev/null; then
        die "reading the manifest of $digest from GHCR failed."
    fi
    if [ "$(sha256_of "$file")" != "${digest#sha256:}" ]; then
        die "the manifest read for $digest does not hash to that digest."
    fi
    if ! jq -e 'type == "object"' "$file" > /dev/null 2>&1; then
        die "the manifest of $digest is not a JSON object."
    fi
}

# Dies unless the manifest is an index with a non-empty manifest list whose
# entries all carry digests. Prints nothing; the caller reads the list.
require_index() {
    local digest=$1 file=$2
    if ! jq -e '
        (((.mediaType // "") | test("index|manifest.list")) or has("manifests"))
        and (.manifests | type == "array" and length > 0
             and all(.[]; (.digest | type == "string")))' "$file" > /dev/null 2>&1; then
        die "$digest is an index without a usable manifest list."
    fi
    if ! jq -e 'all(.manifests[]; .digest | test("^sha256:[0-9a-f]{64}$"))' "$file" > /dev/null 2>&1; then
        die "$digest lists a manifest with a malformed digest."
    fi
}

# A bash regex on the whole string: a value with a second line cannot match.
if [[ ! $IMAGE_DIGEST =~ $DIGEST_RE ]]; then
    echo "Not a sha256 digest: $IMAGE_DIGEST" >&2
    exit 1
fi

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

echo "### Cleanup of the release digest $IMAGE_DIGEST" >> "$SUMMARY"

if ! printf '%s' "$GH_TOKEN" | docker login ghcr.io -u "$GITHUB_ACTOR" --password-stdin > /dev/null 2>&1; then
    die "the GHCR login failed."
fi

# Every version of the package, paginated. Each page is a JSON array; a failed
# page or an unexpected shape stops the run. A version's name is its digest and
# its tags are in metadata.container.tags.
if ! gh api --paginate "$API?per_page=100" > "$WORK/pages.json"; then
    die "listing the GHCR versions failed partway through."
fi
if ! jq -s '[.[][]]' "$WORK/pages.json" > "$WORK/versions.json" 2> /dev/null; then
    die "the GHCR version listing is not JSON."
fi
if ! jq -e 'type == "array" and all(.[];
        (.id | type == "number") and (.name | type == "string")
        and ((.metadata.container.tags // []) | type == "array"))' "$WORK/versions.json" > /dev/null 2>&1; then
    die "the GHCR version listing has an unexpected shape."
fi
# An empty listing or a missing release version means the listing is wrong
# (permissions, pagination, package name). Nothing is deleted on that basis.
if [ "$(jq 'length' "$WORK/versions.json")" -eq 0 ]; then
    die "the GHCR version listing is empty (check the package and the token's access)."
fi
if [ -z "$(jq -r --arg d "$IMAGE_DIGEST" '.[] | select(.name == $d) | .name' "$WORK/versions.json")" ]; then
    die "the release digest is not in the GHCR version listing."
fi

# Digests that a tag points to.
jq -r '.[] | select((.metadata.container.tags // []) | length > 0) | .name' \
    "$WORK/versions.json" > "$WORK/tagged"
if grep -Evq "$DIGEST_RE" "$WORK/tagged"; then
    die "a tagged version has a name that is not a digest."
fi

# The release digest is already tagged (publish-tags ran): the release is
# published, so nothing of it is deleted, its children included.
if in_file "$IMAGE_DIGEST" "$WORK/tagged"; then
    say "Kept $IMAGE_DIGEST: a tag points to it. Nothing was deleted."
    exit 0
fi

# Protected set, built completely before anything is deleted: every tagged
# digest, and every child manifest of a tagged index. A tagged index must list
# manifests; a tagged single manifest has no children.
cp "$WORK/tagged" "$WORK/protected"
n=0
while IFS= read -r tagged_digest; do
    [ -n "$tagged_digest" ] || continue
    n=$((n + 1))
    fetch_manifest "$tagged_digest" "$WORK/tagged-$n.json"
    if jq_test "$WORK/tagged-$n.json" '((.mediaType // "") | test("index|manifest.list")) or has("manifests")'; then
        require_index "$tagged_digest" "$WORK/tagged-$n.json"
        # Only one level is protected. buildx writes a flat index; a nested
        # index would need its own children listed here.
        jq -r '.manifests[].digest' "$WORK/tagged-$n.json" >> "$WORK/protected"
    fi
done < "$WORK/tagged"

# Candidates: the release digest, which must be an index, and the children of its index.
fetch_manifest "$IMAGE_DIGEST" "$WORK/release.json"
require_index "$IMAGE_DIGEST" "$WORK/release.json"
printf '%s\n' "$IMAGE_DIGEST" > "$WORK/candidates"
jq -r '.manifests[].digest' "$WORK/release.json" >> "$WORK/candidates"

# The plan: what to delete, what to keep. Nothing is deleted yet.
: > "$WORK/plan"
while IFS= read -r candidate; do
    [ -n "$candidate" ] || continue
    if in_file "$candidate" "$WORK/protected"; then
        echo "keep $candidate" >> "$WORK/plan"
        continue
    fi
    id=$(jq -r --arg d "$candidate" '.[] | select(.name == $d) | .id' "$WORK/versions.json")
    if [ -z "$id" ]; then
        echo "skip $candidate" >> "$WORK/plan"
    else
        echo "delete $candidate $id" >> "$WORK/plan"
    fi
done < "$WORK/candidates"

# Deletes, only now that the whole plan has been read.
DELETED=0
while read -r action digest id; do
    case $action in
        keep)
            say "Kept $digest: a tag points to it, or a tagged index uses it." ;;
        skip)
            say "Skipped $digest: no GHCR package version has that digest." ;;
        delete)
            if [ -n "$DRY_RUN" ] && [ "$DRY_RUN" != 0 ]; then
                say "Would delete $digest (GHCR version $id)."
            else
                if ! gh api -X DELETE "$API/$id" > /dev/null; then
                    # Earlier deletes in this run may have succeeded, so say so.
                    echo "::error title=Release cleanup::delete of $digest failed"
                    say "Stopped: deleting $digest (GHCR version $id) failed after $DELETED deletion(s) in this run. Check the token has admin access to the package, then list the remaining untagged digests by hand."
                    exit 1
                fi
                say "Deleted $digest (GHCR version $id)."
                DELETED=$((DELETED + 1))
            fi ;;
    esac
done < "$WORK/plan"

say "GHCR: $DELETED version(s) deleted. Docker Hub is not handled here (see the runbook, step 4)."
