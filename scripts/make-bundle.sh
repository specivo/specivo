#!/bin/sh
# Builds the offline deployment bundle, specivo-<version>-bundle.tar.gz.
#
# The list of bundle files lives in this script and nowhere else. `make bundle`
# and the release workflow (.github/workflows/release.yml, job sign) both call
# it, so the two bundles cannot drift apart. `make bundle-check`
# (scripts/check-bundle.sh) pins the list.
#
# Usage, from any directory:
#   scripts/make-bundle.sh VERSION IMAGE_TAR SBOM_FILE OUT_TARBALL [SBOM_SIGNATURE]
#
#   VERSION         release version without the leading "v", e.g. 0.18.0
#   IMAGE_TAR       `docker save` tar of the image, stored as specivo-image.tar
#   SBOM_FILE       CycloneDX SBOM, stored as sbom/<its file name>
#   OUT_TARBALL     the .tar.gz to write
#   SBOM_SIGNATURE  optional Sigstore bundle of SBOM_FILE, stored under sbom/.
#                   Only a signed release has one; a local build omits it.
#
# Every listed source must exist: nothing is skipped. Modes do not depend on
# the caller's umask: directories are 0755, files 0644, and the scripts that
# must stay executable are 0755. The scripts are checked before anything is
# copied.
set -eu
umask 022

# macOS tar and cp would add AppleDouble "._" entries for extended attributes.
COPYFILE_DISABLE=1
export COPYFILE_DISABLE

die() {
    echo "make-bundle: error: $*" >&2
    exit 1
}

if [ "$#" -ne 4 ] && [ "$#" -ne 5 ]; then
    echo "usage: $0 VERSION IMAGE_TAR SBOM_FILE OUT_TARBALL [SBOM_SIGNATURE]" >&2
    exit 2
fi

VERSION=$1
IMAGE_TAR=$2
SBOM_FILE=$3
OUT_TARBALL=$4
SBOM_SIGNATURE=${5:-}

case $VERSION in
    '' | *[!0-9A-Za-z.+_-]*) die "invalid version: '$VERSION'" ;;
esac

# Turn the inputs into absolute paths before changing into the repository root.
abspath() {
    case $1 in
        /*) printf '%s\n' "$1" ;;
        *) printf '%s/%s\n' "$(pwd)" "$1" ;;
    esac
}

IMAGE_ABS=$(abspath "$IMAGE_TAR")
SBOM_ABS=$(abspath "$SBOM_FILE")
OUT_ABS=$(abspath "$OUT_TARBALL")
SIG_ABS=
if [ -n "$SBOM_SIGNATURE" ]; then
    SIG_ABS=$(abspath "$SBOM_SIGNATURE")
fi

ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"

need() {
    [ -f "$1" ] || die "missing bundle file: $1"
}

need_exec() {
    need "$1"
    [ -x "$1" ] || die "not executable in the repository: $1"
}

need "$IMAGE_ABS"
need "$SBOM_ABS"
if [ -n "$SIG_ABS" ]; then
    need "$SIG_ABS"
fi
need docker-compose.yml
need .env.example
need Makefile
need nginx/default.conf
need scripts/configure.py
need_exec scripts/entrypoint.sh
need_exec scripts/download-model.sh
need_exec scripts/pg-upgrade.sh
need docs/INSTALL.md

OUT_DIR=$(dirname "$OUT_ABS")
[ -d "$OUT_DIR" ] || die "no such directory for the bundle: $OUT_DIR"

STAGE=$(mktemp -d) || die "cannot create a temporary directory"
TMP_OUT=
cleanup() {
    rm -rf "$STAGE"
    [ -z "$TMP_OUT" ] || rm -f "$TMP_OUT"
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP

# Same layout that configure.py, the Makefile and docs/INSTALL.md expect.
mkdir -p "$STAGE/nginx" "$STAGE/scripts" "$STAGE/docs" "$STAGE/sbom"

cp -p "$IMAGE_ABS" "$STAGE/specivo-image.tar"
cp -p "$SBOM_ABS" "$STAGE/sbom/"
if [ -n "$SIG_ABS" ]; then
    cp -p "$SIG_ABS" "$STAGE/sbom/"
fi
cp -p docker-compose.yml .env.example Makefile "$STAGE/"
cp -p nginx/default.conf "$STAGE/nginx/"
cp -p scripts/configure.py scripts/entrypoint.sh scripts/download-model.sh \
    scripts/pg-upgrade.sh "$STAGE/scripts/"
cp -p docs/INSTALL.md "$STAGE/docs/"
printf '%s\n' "$VERSION" > "$STAGE/VERSION"

# Set every mode explicitly. The image and SBOM copies come from docker save
# and trivy, whose modes follow the caller's umask, so cp -p alone is not
# enough. Extracting as root would otherwise give the bundle root the 0700
# mode that mktemp chose, and leave every file owned by the builder's uid.
find "$STAGE" -type d -exec chmod 0755 {} +
find "$STAGE" -type f -exec chmod 0644 {} +
chmod 0755 "$STAGE/scripts/entrypoint.sh" "$STAGE/scripts/download-model.sh" \
    "$STAGE/scripts/pg-upgrade.sh"

# Write under a temporary name in the output directory (same file system, so
# the final mv is atomic). mktemp creates the file 0600, so set 0644 before the
# rename. An interrupted run leaves no partial bundle at OUT_ABS.
TMP_OUT=$(mktemp "$OUT_DIR/.bundle.XXXXXX") || die "cannot create a temporary bundle file"
chmod 0644 "$TMP_OUT"
if tar --version 2> /dev/null | grep -q 'GNU tar'; then
    tar -C "$STAGE" --owner=0 --group=0 --numeric-owner -czf "$TMP_OUT" .
else
    tar -C "$STAGE" --uid 0 --gid 0 -czf "$TMP_OUT" .
fi
mv "$TMP_OUT" "$OUT_ABS"
TMP_OUT=""

echo "Bundle written: $OUT_TARBALL"
