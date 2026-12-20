# Vulnerability assessments for release images

A Vulnerability Exploitability eXchange (VEX) statement records the impact of a
specific advisory on a specific Specivo image. The SBOM lists the image's
components. A VEX statement describes whether a reported vulnerability affects
the assessed image and gives the evidence behind that decision.

This document defines the format and the handoff for future publication.
The current [release gate](security-scanning.md) does not consume VEX.

## Format and scope

Use [OpenVEX v0.2.0](https://github.com/openvex/spec/blob/main/OPENVEX-SPEC.md).
Trivy and Grype accept OpenVEX files through `--vex`. Confirm import and
matching against the deployed version of any commercial scanner before offering
support for it. If a consumer needs another VEX format, derive it from the
reviewed statements.

Identify the product with an OCI package URL that includes the repository and
the **platform manifest digest**. A multi-platform index or release tag can
select a different manifest. List each assessed manifest and registry alias
explicitly. Identify the affected package by its exact package URL from the
image inventory, including version and relevant qualifiers. Use the same
advisory identifier that the scanner reports, with aliases where applicable.

The example below uses fictional identifiers and is for format validation only.

```json
{
  "@context": "https://openvex.dev/ns/v0.2.0",
  "@id": "https://example.com/security/vex/example.json",
  "author": "Example Release Team",
  "timestamp": "2026-12-01T00:00:00Z",
  "version": 1,
  "statements": [
    {
      "vulnerability": { "name": "CVE-2099-0001" },
      "products": [
        {
          "@id": "pkg:oci/example@sha256%3A0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef?repository_url=registry.example.com/example",
          "subcomponents": [
            { "@id": "pkg:deb/debian/example@1.2.3?arch=amd64&distro=debian-13" }
          ]
        }
      ],
      "status": "not_affected",
      "justification": "vulnerable_code_not_present",
      "impact_statement": "In this fictional example the packaged build omits the affected optional module."
    }
  ]
}
```

## Triage and review

1. A release maintainer starts from the unfiltered scanner result and records
   the advisory, exact component and build, platform digest, and upstream
   evidence. Assign `under_investigation` while the evidence is incomplete.
2. Use `affected` with the action operators should take when impact is
   confirmed. Use `fixed` only with evidence of a patched package or change
   present in the specified digest. A missing upstream fix is still an
   affected finding.
3. For `not_affected`, record the OpenVEX justification plus a concise impact
   statement. Keep the upstream advisory, inventory or build evidence, and
   relevant defensive test or code review in the review record. Check supported
   configurations and the code shipped in that architecture. A default setting
   or an unused feature in one installation is insufficient evidence.
4. A second maintainer verifies the status, evidence, and digest scope. Record
   the approval date, owner, and review-by date with the source record. A
   changed advisory, package, configuration assumption, or image digest
   requires review. Drop expired statements from the publication and scanner
   input until a maintainer reapproves them.

Keep unpublished findings and raw security evidence in a restricted review
record. Commit approved, public-safe summaries under `security/vex/` when
the first statement is proposed. Generate the public document from those
records. When CI starts consuming the reviewed VEX, remove duplicate image
decisions from `.trivyignore` if present. For corrections, retain the document ID
and issuance timestamp, increment the version, set `last_updated`, and publish
the replacement for the same subject. Preserve the history.

## Release handoff

The release owner approves the publication and verifies matching in both
scanners before any statement can change the release gate.

- Assemble `specivo-X.Y.Z.openvex.json` for the platform manifest digests in
  the verified OCI index from `build-layout`. The current gates scan amd64.
  Assess and verify matching on arm64 separately before covering it. Validate against the
  [OpenVEX schema](https://github.com/openvex/spec/blob/main/openvex_json_schema.json)
  and compare scans with and without VEX on the same platform, digest, scanner
  version and advisory database. Only the reviewed records should move to the
  suppressed results. An unrelated finding and a different digest should
  remain visible. Check layout input separately because it may identify the
  image differently from the pushed digest.
- Pass the reviewed local file, its SHA-256, and the assessed digests through
  the gates to signing. Check the file against the recorded hash in every job
  that uses it. Gate scans use the reviewed file by path. For a registry
  attestation, extract the predicate from the verified attestation and pass
  that exact file to the scanner.
  Use the existing [release identity](../deployment.md#software-bill-of-materials-and-signatures)
  to sign the public document as a blob and verify it before publishing.
  Attach an OpenVEX attestation to the matching immutable image subjects on
  Docker Hub and GHCR. Verify the attestation identity, predicate type and
  subject digest. Keep registry and signing permissions in the existing jobs
  responsible for those operations.
- Publish the document and its Sigstore bundle alongside the SBOM in the GitHub
  Release assets and include the same files in the offline bundle before
  signing the bundle. Include the statement review-by dates in signed
  metadata bound to the document ID, version, and SHA-256. Carry that metadata
  in the offline bundle. Check that the signed document, its attestation
  predicate and the bundled copy contain the same statements.
- Keep unfiltered SARIF for triage. Enable filtering in the blocking Trivy
  checks only after the release owner has verified exact-digest matching in
  the pre-push layout and the post-push scan. Missing, invalid, expired or
  mismatched records leave the original scanner findings visible.

## Operator use

Once a release includes a VEX file, verify its blob signature using the release
identity and Sigstore bundle as for the signed SBOM. Resolve the appropriate
platform image to the assessed digest before scanning.

```bash
trivy image --vex specivo-X.Y.Z.openvex.json --show-suppressed "$IMAGE_BY_DIGEST"
grype "$IMAGE_BY_DIGEST" --vex specivo-X.Y.Z.openvex.json --show-suppressed
```

The VEX applies to the assessed Specivo image and components. Scan external
databases, container hosts, and images you rebuild or extend separately.
For a disagreement, include the image digest, platform, advisory ID, package
URL, document version and scanner version in the report. Send unpublished
security details through GitHub private vulnerability reporting or contact a
maintainer privately if that option is unavailable.

Check the latest signed revision and review-by dates before relying on a
downloaded or bundled copy. Keep the unfiltered scanner results when the
review date has passed or the signed review metadata is unavailable.

Scanner references are available for [Trivy](https://trivy.dev/docs/latest/guide/supply-chain/vex/)
and [Grype](https://oss.anchore.com/docs/guides/vulnerability/filter-results/#use-vex-documents).
