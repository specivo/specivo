#!/bin/sh
# Checks the offline bundle (`make bundle-check`). Builds bundles from dummy
# inputs in a temporary directory with scripts/make-bundle.sh, asserts the exact
# file list and the executable bits, and cleans up. It does not build the image.
#
# The expected list below is written out by hand on purpose: a file added to or
# dropped from make-bundle.sh must also change this check.
set -eu
# A permissive umask: the dummy inputs below get 0666 modes, and the bundle
# must still come out with the exact modes that assert_modes checks.
umask 000

COPYFILE_DISABLE=1
export COPYFILE_DISABLE

die() {
    echo "check-bundle: FAILED: $*" >&2
    exit 1
}

ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"

TMP=$(mktemp -d) || die "cannot create a temporary directory"
trap 'rm -rf "$TMP"' EXIT

VERSION=0.0.0-check
SBOM="specivo-$VERSION.cdx.json"
IN="$TMP/in"
mkdir -p "$IN"
printf 'dummy image tar\n' > "$IN/image.tar"
printf '{"bomFormat":"CycloneDX","components":[]}\n' > "$IN/$SBOM"
printf '{"dummy":"sigstore bundle"}\n' > "$IN/$SBOM.sigstore.json"

# Sorted tar listing of an archive, one name per line.
listing() {
    tar -tzf "$1" | LC_ALL=C sort
}

# The full expected list, as written by make-bundle.sh.
expected_unsigned() {
    cat <<EOF
./
./.env.example
./Makefile
./VERSION
./docker-compose.yml
./docs/
./docs/INSTALL.md
./nginx/
./nginx/default.conf
./sbom/
./sbom/$SBOM
./scripts/
./scripts/configure.py
./scripts/download-model.sh
./scripts/entrypoint.sh
./scripts/pg-upgrade.sh
./specivo-image.tar
EOF
}

# The signed release adds the SBOM's Sigstore bundle under sbom/.
expected_signed() {
    expected_unsigned
    echo "./sbom/$SBOM.sigstore.json"
}

assert_list() {
    # $1 archive, $2 expected list file, $3 label
    listing "$1" > "$TMP/got.txt"
    LC_ALL=C sort "$2" > "$TMP/want.txt"
    if ! diff -u "$TMP/want.txt" "$TMP/got.txt" > "$TMP/diff.txt"; then
        cat "$TMP/diff.txt" >&2
        die "$3: file list differs from the expected list"
    fi
    echo "ok: $3 lists exactly the expected files"
}

assert_modes() {
    # $1 archive. Every file is 0644 and the three scripts are 0755, whatever
    # the umask was when the inputs were written. Directories are checked above.
    tar -tvzf "$1" > "$TMP/modes.txt"
    awk '
        /^d/ { next }
        {
            name = $NF
            want = "-rw-r--r--"
            if (name ~ /^\.\/scripts\/(entrypoint|download-model|pg-upgrade)\.sh$/) {
                want = "-rwxr-xr-x"
                seen[name] = 1
            }
            if ($1 != want) {
                printf "%s has mode %s, want %s\n", name, $1, want > "/dev/stderr"
                bad = 1
            }
        }
        END {
            for (n in seen) count++
            if (count != 3) { print "a script is missing from the bundle" > "/dev/stderr"; bad = 1 }
            exit bad
        }
    ' "$TMP/modes.txt" || die "file modes in $1 are not the expected modes"
    echo "ok: file modes are 0644, and 0755 for the scripts"
}

# 1. The make bundle target: unsigned SBOM, no signature argument.
sh "$ROOT/scripts/make-bundle.sh" "$VERSION" "$IN/image.tar" "$IN/$SBOM" \
    "$TMP/unsigned.tar.gz" > /dev/null
expected_unsigned > "$TMP/expect-unsigned.txt"
assert_list "$TMP/unsigned.tar.gz" "$TMP/expect-unsigned.txt" "unsigned bundle"
assert_modes "$TMP/unsigned.tar.gz"

# 2. The release workflow: the same script with the Sigstore bundle as fifth argument.
sh "$ROOT/scripts/make-bundle.sh" "$VERSION" "$IN/image.tar" "$IN/$SBOM" \
    "$TMP/signed.tar.gz" "$IN/$SBOM.sigstore.json" > /dev/null
expected_signed > "$TMP/expect-signed.txt"
assert_list "$TMP/signed.tar.gz" "$TMP/expect-signed.txt" "signed bundle"
assert_modes "$TMP/signed.tar.gz"

# 3. The bundle root is 0755 and every entry belongs to root, so extracting
#    as root gives the same tree on any builder.
tar -tvzf "$TMP/signed.tar.gz" > "$TMP/verbose.txt"
awk '$NF == "./" && $1 != "drwxr-xr-x" { bad = 1 } END { exit bad }' "$TMP/verbose.txt" \
    || die "bundle root is not drwxr-xr-x"
# GNU tar prints the owner as "0/0", bsdtar as uid "0" in the second column.
if awk '$2 != "0/0" && $2 != "0" && $2 != "root/root" { bad = 1 } END { exit !bad }' "$TMP/verbose.txt"; then
    die "an entry is not owned by root"
fi
echo "ok: bundle root is 0755 and entries are owned by root"

# 4. The VERSION file carries the version that was passed.
tar -xzf "$TMP/signed.tar.gz" -C "$TMP" ./VERSION
[ "$(cat "$TMP/VERSION")" = "$VERSION" ] || die "VERSION file does not hold $VERSION"
echo "ok: VERSION file holds $VERSION"

echo "check-bundle: all checks passed"
