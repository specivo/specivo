# Security scanning with Trivy

[Trivy](https://trivy.dev/) scans the repository and both Docker images in two
GitHub Actions workflows:

| Workflow | When | What | Blocks? |
|---|---|---|---|
| `trivy.yml`, job `repository` | push to `main`, pull requests, weekly, manual | `uv.lock` (vulnerabilities; `frontend/package-lock.json` holds only build-time dev dependencies, which Trivy skips), the Dockerfile (misconfigurations), the committed tree (secrets) | No. Results go to the Security tab (code scanning, category `trivy-fs`) |
| `trivy.yml`, job `published-image` | weekly, manual | `specivo/specivo:latest` and `specivo/specivo:latest-media` from Docker Hub | No. Each image has a primary code-scanning category and a separate category for unfixed OS vulnerabilities |
| `release.yml`, job `scan-image` | release tag | the linux/amd64 images in the OCI layouts from `build-layout`, which `push-by-digest` then pushes (built with `no-cache`) | **Yes.** Nothing is pushed to Docker Hub or GHCR until it passes |
| `release.yml`, job `rescan-digest` | release tag | the bytes that were pushed, by digest (`docker.io/specivo/specivo@<digest>`), same settings | **Yes.** Nothing is signed or tagged until it passes |

The release gate fails on HIGH or CRITICAL vulnerabilities **that have a fixed
version** (`--ignore-unfixed`). A Debian package with no fix upstream doesn't
block a release. The release workflow retains both full SARIF reports as artifacts.
The weekly scan uploads every finding to code scanning. It routes unfixed OS
findings to `trivy-image-latest-unfixed-os` or `trivy-image-media-latest-unfixed-os`.

Shared settings (skipped directories and files) are in `trivy.yaml` at the repo
root, which Trivy reads automatically when run from there. The Trivy version
is pinned as `TRIVY_VERSION` in both workflows; use the same version locally.

## Running it locally

From the repo root, with the Trivy version from the workflows:

```bash
# Repository: what trivy.yml reports
trivy fs --scanners vuln,misconfig,secret .

# Release gate: what release.yml enforces
docker buildx build --platform linux/amd64 --load -t specivo-release-scan:local .
docker buildx build --platform linux/amd64 --load --target media -t specivo-release-scan:local-media .
for tag in local local-media; do
  trivy image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed \
    --exit-code 1 "specivo-release-scan:$tag"
done
```

Run builds from a clean checkout. The build context excludes local `.env` files.

## When the release gate fails

The `scan-image` job's log prints a table of the findings, and its
`trivy-image-sarif` artifact contains the full results for each image, including unfixed findings. For each row:

1. **A Python package** (Type `python-pkg`): upgrade it in `uv.lock`
   (`uv lock --upgrade-package NAME`), run the tests, and cut the release
   again. Fixes in transitive dependencies are handled the same way.
2. **A Debian package** (Type `debian`): the Dockerfile already runs
   `apt-get upgrade`, so a fix that Debian has published is picked up by
   rebuilding. The release build uses no cache (`no-cache: true`), so a
   re-tagged release always gets the current packages. Bump the base image if
   the fix is in a newer Debian release.
3. **No fix can ship now** (the fixed version breaks Specivo, or the
   vulnerable code is unreachable): accept it in `.trivyignore`, with a reason
   and an expiry date, and get that change reviewed like any other:

   ```text
   # somepkg: affects the XML exporter only, which Specivo doesn't use.
   # The fixed release needs Python 3.13; revisit with the base image bump.
   CVE-2026-00000 exp:2027-01-31
   ```

   Trivy ignores an entry after its `exp:` date, so the gate fails again and
   the decision is revisited instead of forgotten. Don't add entries without
   an expiry, and don't widen the gate (`--severity`, `--exit-code`) to get a
   release out.

A failing gate stops `push-by-digest` and everything after it: nothing is pushed.
A failing `rescan-digest` happens after the push. It stops the signatures and
the tags, so the digest is never tagged. What remains is an untagged digest in
Docker Hub and GHCR, reachable only by its digest. Once the fix is on the
release branch, tag the release again from the fixed commit. A cleanup job
that deletes such a digest is a follow-up.

## SBOM and signatures on release

Since 0.18.0; earlier releases have no SBOM, no SBOM attestation and no
signatures (only BuildKit's default minimal provenance), and the user docs say
so. `release.yml` runs these jobs in order. A tag that is not a release
version (`vX.Y.Z` with an optional `-suffix`) fails the first step of
`build-layout`, so nothing is built or pushed for it.

| Job | What | Permissions |
|---|---|---|
| `build-layout` | Builds each image for both platforms with `no-cache` into its own OCI layout, with `sbom: true` and `provenance: mode=max`. Records both index digests and uploads the layouts together | `contents: read` |
| `scan-image` | Runs the gate on the linux/amd64 manifest from each verified layout. Trivy reads a one-manifest view of each layout | `contents: read` |
| `push-by-digest` | Runs after the gate passes. Copies both layouts to Docker Hub and GHCR with `docker buildx imagetools create --tag <repo>@<digest>`, so no tag is set. Then reads back what each registry serves and checks that the bytes hash to the digest, both platforms and both attestations are present, and the scanned amd64 manifest is in the index | `packages: write` |
| `rescan-digest` | Trivy scans both pushed digests (`docker.io/specivo/specivo@<digest>`, linux/amd64) with the gate's settings. Nothing is signed or tagged unless it passes | `contents: read` |
| `sbom` | Trivy writes `specivo-<version>.cdx.json` (CycloneDX, `--scanners license`, so no vulnerability data) from the application image digest. Outputs the file's SHA-256 | `contents: read` |
| `sign` | Checks the SBOM against the SHA-256 that `sbom` output. cosign keyless: signs both image digests and the SBOM file, verifies them against the release identity and this commit, builds the offline bundle from both signed digests, then signs and verifies the bundle tarball | `id-token: write` (this job only) |
| `publish-tags` | After the signatures: `docker buildx imagetools create` tags both signed digests on both registries. The application gets `X.Y.Z`, `X.Y` and `latest` on a final release. The media image gets the same tags with `-media` appended. Pre-releases get only their version tags. Each tag is resolved and must equal the signed digest | `packages: write` |
| `create-release` | Verifies the signatures of both image digests and of the three files against the release identity and this commit, then publishes the files that `sign` produced. Runs after `publish-tags` | `contents: write`, `packages: read` |

The scans, signatures and tags reference the two index digests recorded by
`build-layout`. The gate scans the linux/amd64 manifest of each layout before the
layout is pushed. The registry check verifies the index bytes and confirms that
the scanned manifest is in that index. The rescan repeats the gate against the
published digests. Both indices also include an arm64 image.

The SBOM and its signature are also inside the offline bundle under `sbom/`.
The bundle is built after the SBOM is signed, so it can't contain its own
signature. Its signature is a release asset next to the tarball.

The identity pattern (`RELEASE_IDENTITY_REGEXP` in `release.yml`, with
`RELEASE_REPOSITORY`) and the public verification commands are in
[docs/deployment.md](../deployment.md#software-bill-of-materials-and-signatures).
Change both together.

To make the same SBOM locally, from an image built on your machine (not
signed):

```bash
make sbom                                   # specivo/specivo:<VERSION> (or IMAGE=...)
```

`make bundle` runs it and puts the file in `sbom/`; that bundle is not signed.
Local Trivy may be a different version from `TRIVY_VERSION`; run the release's
version when you need the output to match CI.

## Vulnerability assessments

The [release VEX process](vex.md) defines how to assess individual findings,
bind the result to an image digest, and verify scanner matching before a
reviewed statement is used in the release gate.

## Reading the weekly report

Findings from `trivy.yml` appear under Security → Code scanning. They don't
fail any check. A HIGH or CRITICAL finding with a fixed version there means
the next release gate will fail on it too, so fix it on the release branch
before tagging.
