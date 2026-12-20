# Security scanning with Trivy

[Trivy](https://trivy.dev/) scans the repository and the Docker image in two
GitHub Actions workflows:

| Workflow | When | What | Blocks? |
|---|---|---|---|
| `trivy.yml`, job `repository` | push to `main`, pull requests, weekly, manual | `uv.lock` (vulnerabilities; `frontend/package-lock.json` holds only build-time dev dependencies, which Trivy skips), the Dockerfile (misconfigurations), the committed tree (secrets) | No. Results go to the Security tab (code scanning, category `trivy-fs`) |
| `trivy.yml`, job `published-image` | weekly, manual | `specivo/specivo:latest` from Docker Hub | No. Category `trivy-image-latest` |
| `release.yml`, job `scan-image` | release tag | the linux/amd64 image inside the OCI layout that `build-layout` built, the same bytes `push-by-digest` then pushes (built with `no-cache`) | **Yes.** Nothing is pushed to Docker Hub or GHCR until it passes |
| `release.yml`, job `rescan-digest` | release tag | the bytes that were pushed, by digest (`docker.io/specivo/specivo@<digest>`), same settings | **Yes.** Nothing is signed or tagged until it passes |

The release gate fails on HIGH or CRITICAL vulnerabilities **that have a fixed
version** (`--ignore-unfixed`). A Debian package with no fix upstream doesn't
block a release; there is nothing to upgrade to.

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
trivy image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed \
  --exit-code 1 specivo-release-scan:local
```

The image build copies the build context, so run it from a clean checkout (a
local `.env` would be copied in and show up in a secret scan).

## When the release gate fails

The `scan-image` job's log prints a table of the findings, and its
`trivy-image-sarif` artifact holds the same results as SARIF. For each row:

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
| `build-layout` | Builds both platforms once with `no-cache` into an OCI layout (a directory, not pushed), with `sbom: true` and `provenance: mode=max`. Records the layout's index digest as the job output and uploads the layout as an artifact | `contents: read` |
| `scan-image` | Runs the gate on the linux/amd64 image in that layout. A copy of the layout that lists only that manifest is what Trivy reads, because Trivy 0.75 ignores `--platform` for layouts. Checks the layout's index digest first | `contents: read` |
| `push-by-digest` | Runs after the gate passes. Copies the same layout to Docker Hub and GHCR with `docker buildx imagetools create --tag <repo>@<digest>`, so no tag is set. Then reads back what each registry serves and checks that the bytes hash to the digest, both platforms and both attestations are present, and the scanned amd64 manifest is in the index | `packages: write` |
| `rescan-digest` | Trivy scans the pushed digest (`docker.io/specivo/specivo@<digest>`, linux/amd64) with the gate's settings. Nothing is signed or tagged unless it passes | `contents: read` |
| `sbom` | Trivy writes `specivo-<version>.cdx.json` (CycloneDX, `--scanners license`, so no vulnerability data) from the same digest. Outputs the file's SHA-256 | `contents: read` |
| `sign` | Checks the SBOM against the SHA-256 that `sbom` output. cosign keyless: signs both image digests and the SBOM file, verifies them against the release identity and this commit, builds the offline bundle from the signed digest, then signs and verifies the bundle tarball | `id-token: write` (this job only) |
| `publish-tags` | After the signatures: `docker buildx imagetools create` tags the signed digest on both registries. A final release gets `X.Y.Z`, `X.Y` and `latest`; a pre-release gets only `X.Y.Z-suffix`. Each tag is resolved and must equal the signed digest | `packages: write` |
| `create-release` | Verifies the signatures of both image digests and of the three files against the release identity and this commit, then publishes the files that `sign` produced. Runs after `publish-tags` | `contents: write`, `packages: read` |

The digest is one job output, `build-layout`'s `digest`, and every later job
reads it from there. The gate, the rescan, the SBOM, the signatures and the tags
therefore refer to the same value.

The gate and the rescan scan the linux/amd64 image only. The arm64 manifest of
the index is not scanned here; it comes from the same Dockerfile and lockfile.

The gate and the push use one build. The layout is built once, the gate scans
it, and only then is that same layout pushed by digest. `push-by-digest` checks
that each registry serves the layout's index digest, so the scanned bytes are
the pushed bytes. The rescan then checks the published digest again. Limit: the
layout is passed between jobs as a workflow artifact. `scan-image` and
`push-by-digest` hash every blob against its file name before they use the
layout, and the pushed index must hash to the digest, so the artifact is trusted
only as far as those hashes.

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
