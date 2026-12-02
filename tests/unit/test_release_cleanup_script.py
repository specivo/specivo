"""scripts/delete-untagged-digest.sh fails closed and deletes only the untagged release digest.

The script is run for real under bash, with fake ``gh`` and ``docker`` commands
on PATH. The fakes serve manifests whose digests are the sha256 of their bytes,
so the script's hash check is exercised. No network is used, and the delete
command only writes to a log file.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "delete-untagged-digest.sh"
INDEX_TYPE = "application/vnd.oci.image.index.v1+json"
LEAF_TYPE = "application/vnd.oci.image.manifest.v1+json"

needs_tools = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="the script needs bash and jq",
)

GH_SHIM = """#!/usr/bin/env bash
case "$*" in
  *"-X DELETE"*) echo "$*" >> "$STUB_LOG"; exit 0 ;;
esac
case "${STUB_GH_MODE:-ok}" in
  partial) cat "$STUB_DIR/page1.json"; echo; exit 1 ;;
  garbage) echo "<html>not json</html>"; exit 0 ;;
  empty) echo "[]"; exit 0 ;;
esac
cat "$STUB_DIR/pages.json"
"""

DOCKER_SHIM = """#!/usr/bin/env bash
if [ "$1" = "login" ]; then cat > /dev/null; exit 0; fi
# docker buildx imagetools inspect <repo>@<digest> --raw
digest=${4##*@}
if [ "${STUB_DOCKER_FAIL:-}" = "$digest" ]; then echo "registry error" >&2; exit 1; fi
if [ ! -f "$STUB_DIR/raw/$digest" ]; then echo "no such manifest" >&2; exit 1; fi
cat "$STUB_DIR/raw/$digest"
"""


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _manifest(media: str, children: list[str] | None = None) -> bytes:
    body: dict = {"schemaVersion": 2, "mediaType": media}
    if children is not None:
        body["manifests"] = [{"digest": d, "mediaType": LEAF_TYPE} for d in children]
    return json.dumps(body, sort_keys=True).encode()


@dataclass
class Release:
    """A small registry: one tagged release, one untagged release, shared and unshared children."""

    root: Path
    raw: dict[str, bytes] = field(default_factory=dict)
    versions: list[dict] = field(default_factory=list)
    # Digests by name, for the scenario's assertions.
    tagged: str = ""
    release: str = ""
    shared: str = ""
    unshared: str = ""

    def env(self, **extra: str) -> dict[str, str]:
        bin_dir = self.root / "bin"
        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "STUB_DIR": str(self.root),
            "STUB_LOG": str(self.root / "deletes.log"),
            "GITHUB_STEP_SUMMARY": str(self.root / "summary.md"),
            "GH_TOKEN": "token-value",
            "GITHUB_ACTOR": "release-bot",
            "IMAGE_DIGEST": self.release,
        }
        env.update(extra)
        return env

    def write(self) -> None:
        raw_dir = self.root / "raw"
        raw_dir.mkdir(exist_ok=True)
        for digest, data in self.raw.items():
            (raw_dir / digest).write_bytes(data)
        (self.root / "pages.json").write_text(json.dumps(self.versions) + json.dumps([]) + "\n")
        (self.root / "page1.json").write_text(json.dumps(self.versions[:1]) + "\n")
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        for name, body in (("gh", GH_SHIM), ("docker", DOCKER_SHIM)):
            shim = bin_dir / name
            shim.write_text(body)
            shim.chmod(0o755)

    def deletes(self) -> list[str]:
        log = self.root / "deletes.log"
        return log.read_text().splitlines() if log.exists() else []

    def summary(self) -> str:
        path = self.root / "summary.md"
        return path.read_text() if path.exists() else ""


def _version(vid: int, digest: str, tags: list[str] | None = None) -> dict:
    return {"id": vid, "name": digest, "metadata": {"container": {"tags": tags or []}}}


def build_release(root: Path, tagged_content: bytes | None = None, *, release_tagged: bool = False) -> Release:
    """Tagged 0.17.0 (index using `shared`), and a release index using `shared` and `unshared`."""
    reg = Release(root=root)
    reg.shared = _digest(b"shared leaf")
    reg.unshared = _digest(b"unshared leaf")
    tagged_index = tagged_content if tagged_content is not None else _manifest(INDEX_TYPE, [reg.shared])
    reg.tagged = _digest(tagged_index)
    reg.raw[reg.tagged] = tagged_index
    reg.release = _digest(_manifest(INDEX_TYPE, [reg.shared, reg.unshared]))
    reg.raw[reg.release] = _manifest(INDEX_TYPE, [reg.shared, reg.unshared])
    reg.versions = [
        _version(101, reg.tagged, ["0.17.0", "latest"]),
        _version(104, reg.shared),
        _version(105, reg.unshared),
        _version(103, reg.release, ["0.18.0"] if release_tagged else []),
    ]
    reg.write()
    return reg


def _run(reg: Release, **extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(SCRIPT)], env=reg.env(**extra), capture_output=True, text=True, check=False)


@needs_tools
def test_success_deletes_only_the_untagged_release_digest_and_its_unshared_child(tmp_path: Path) -> None:
    reg = build_release(tmp_path)
    result = _run(reg)
    assert result.returncode == 0, result.stderr
    assert reg.deletes() == [
        "api -X DELETE /orgs/specivo/packages/container/specivo/versions/103",
        "api -X DELETE /orgs/specivo/packages/container/specivo/versions/105",
    ]
    assert "Kept " + reg.shared in reg.summary()


@needs_tools
def test_a_failed_listing_partway_through_deletes_nothing(tmp_path: Path) -> None:
    reg = build_release(tmp_path)
    result = _run(reg, STUB_GH_MODE="partial")
    assert result.returncode != 0
    assert reg.deletes() == []
    assert "Aborted, nothing was deleted" in reg.summary()


@needs_tools
def test_an_empty_listing_deletes_nothing(tmp_path: Path) -> None:
    reg = build_release(tmp_path)
    result = _run(reg, STUB_GH_MODE="empty")
    assert result.returncode != 0
    assert reg.deletes() == []
    assert "listing is empty" in reg.summary()


@needs_tools
def test_a_listing_that_is_not_json_deletes_nothing(tmp_path: Path) -> None:
    reg = build_release(tmp_path)
    result = _run(reg, STUB_GH_MODE="garbage")
    assert result.returncode != 0
    assert reg.deletes() == []
    assert "not JSON" in reg.summary()


@needs_tools
def test_a_failed_inspect_of_a_tagged_index_deletes_nothing(tmp_path: Path) -> None:
    reg = build_release(tmp_path)
    result = _run(reg, STUB_DOCKER_FAIL=reg.tagged)
    assert result.returncode != 0
    assert reg.deletes() == []
    assert "reading the manifest of" in reg.summary()


@needs_tools
def test_a_tagged_index_that_is_not_json_deletes_nothing(tmp_path: Path) -> None:
    junk = b"not json at all"
    reg = build_release(tmp_path, tagged_content=junk)
    result = _run(reg)
    assert result.returncode != 0
    assert reg.deletes() == []
    assert "not a JSON object" in reg.summary()


@needs_tools
def test_a_tagged_index_with_an_empty_manifest_list_deletes_nothing(tmp_path: Path) -> None:
    empty_index = _manifest(INDEX_TYPE, [])
    reg = build_release(tmp_path, tagged_content=empty_index)
    result = _run(reg)
    assert result.returncode != 0
    assert reg.deletes() == []
    assert "without a usable manifest list" in reg.summary()


@needs_tools
def test_a_release_manifest_that_does_not_hash_to_its_digest_deletes_nothing(tmp_path: Path) -> None:
    reg = build_release(tmp_path)
    (tmp_path / "raw" / reg.release).write_bytes(b'{"tampered": true}')
    result = _run(reg)
    assert result.returncode != 0
    assert reg.deletes() == []
    assert "does not hash to that digest" in reg.summary()


@needs_tools
def test_a_tagged_release_digest_is_kept_and_nothing_is_deleted(tmp_path: Path) -> None:
    reg = build_release(tmp_path, release_tagged=True)
    result = _run(reg)
    assert result.returncode == 0, result.stderr
    assert reg.deletes() == []
    assert "Nothing was deleted" in reg.summary()


@needs_tools
def test_a_digest_with_a_second_line_is_refused(tmp_path: Path) -> None:
    reg = build_release(tmp_path)
    result = _run(reg, IMAGE_DIGEST=reg.release + "\n" + reg.unshared)
    assert result.returncode == 1
    assert reg.deletes() == []


@needs_tools
def test_a_failed_delete_stops_the_run_with_a_summary(tmp_path: Path) -> None:
    reg = build_release(tmp_path)
    gh = tmp_path / "bin" / "gh"
    gh.write_text(GH_SHIM.replace('echo "$*" >> "$STUB_LOG"; exit 0', "exit 1"))
    gh.chmod(0o755)
    result = _run(reg)
    assert result.returncode != 0
    assert "deleting" in reg.summary() and "failed" in reg.summary()


@needs_tools
def test_a_delete_failing_after_an_earlier_one_says_so(tmp_path: Path) -> None:
    reg = build_release(tmp_path)
    gh = tmp_path / "bin" / "gh"
    # The first delete succeeds, the second fails.
    gh.write_text(
        GH_SHIM.replace(
            'echo "$*" >> "$STUB_LOG"; exit 0',
            'echo "$*" >> "$STUB_LOG"; grep -q "/105$" <<< "$*" && exit 1; exit 0',
        )
    )
    gh.chmod(0o755)
    result = _run(reg)
    assert result.returncode != 0
    assert len(reg.deletes()) == 2
    summary = reg.summary()
    assert "after 1 deletion(s)" in summary
    assert "Aborted, nothing was deleted" not in summary


@needs_tools
def test_dry_run_true_deletes_nothing(tmp_path: Path) -> None:
    reg = build_release(tmp_path)
    result = _run(reg, DRY_RUN="true")
    assert result.returncode == 0, result.stderr
    assert reg.deletes() == []
    assert "Would delete" in reg.summary()


@needs_tools
def test_a_tagged_index_with_a_non_string_media_type_stops_the_run(tmp_path: Path) -> None:
    # jq's test() fails on a number, so the run must stop rather than treat the index as a leaf.
    odd = json.dumps({"mediaType": 7, "manifests": []}, sort_keys=True).encode()
    reg = build_release(tmp_path, tagged_content=odd)
    result = _run(reg)
    assert result.returncode != 0
    assert reg.deletes() == []
    assert "could not read" in reg.summary()
