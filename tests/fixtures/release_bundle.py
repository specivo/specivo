"""Build the offline release bundle from dummy inputs and read back its file list.

``scripts/make-bundle.sh`` holds the only list of bundle files; ``make bundle``
and the release workflow both call it. Tests that care about what the bundle
contains build a real bundle with it, the way ``scripts/check-bundle.sh`` does,
instead of parsing shell text. Needs ``sh`` and ``tar``; no image, no Docker.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
MAKE_BUNDLE = "scripts/make-bundle.sh"
BUNDLE_TOOLS_MISSING = shutil.which("sh") is None or shutil.which("tar") is None


def build_bundle(work_dir: Path, *, signed: bool) -> set[str]:
    """Run make-bundle.sh with dummy inputs in *work_dir*; return the bundle's file paths.

    Paths are relative to the bundle root (``scripts/configure.py``); directories
    are left out. ``signed`` passes an SBOM signature as the release workflow does.
    """
    version = "0.0.0-test"
    sbom = work_dir / f"specivo-{version}.cdx.json"
    image = work_dir / "image.tar"
    out = work_dir / ("signed.tar.gz" if signed else "unsigned.tar.gz")
    image.write_text("dummy image tar\n")
    sbom.write_text('{"bomFormat":"CycloneDX","components":[]}\n')
    args = ["sh", str(ROOT / MAKE_BUNDLE), version, str(image), str(sbom), str(out)]
    if signed:
        signature = work_dir / f"{sbom.name}.sigstore.json"
        signature.write_text('{"dummy":"sigstore bundle"}\n')
        args.append(str(signature))
    result = subprocess.run(args, cwd=work_dir, capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"{MAKE_BUNDLE} failed:\n{result.stderr}"
    with tarfile.open(out, "r:gz") as tar:
        return {m.name.removeprefix("./") for m in tar.getmembers() if not m.isdir()}


def release_workflow_runs() -> list[str]:
    """The ``run`` scripts of every step of the release workflow."""
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text())
    return [str(step["run"]) for job in workflow["jobs"].values() for step in job.get("steps", []) if "run" in step]


def release_bundle_step() -> str:
    """The ``run`` script of the release workflow step that builds the bundle."""
    runs = [run for run in release_workflow_runs() if MAKE_BUNDLE in run]
    assert len(runs) == 1, f"expected one release step that calls {MAKE_BUNDLE}, found {len(runs)}"
    return runs[0]


def make_bundle_recipe() -> str:
    """The recipe of the Makefile's ``bundle`` target."""
    lines = (ROOT / "Makefile").read_text().splitlines()
    start = next(i for i, line in enumerate(lines) if re.match(r"bundle:(?:\s|$)", line)) + 1
    recipe = []
    for line in lines[start:]:
        if not line.startswith("\t"):
            break
        recipe.append(line)
    return "\n".join(recipe)


# A command that could add to, rewrite or replace a finished bundle tarball, at the
# start of a shell command (not ``.tar`` inside a file name), or a redirect into one.
_REWRITES = re.compile(
    r"(?:^|[;&|(]\s*)(?:sudo\s+)?(?:tar|gzip|gunzip|zcat|cp|mv|rsync|install|dd)\b"
    r"|>>?\s*\S*-bundle\.tar"
)


def lines_that_rewrite_the_bundle(text: str) -> list[str]:
    """Lines of *text* that touch a ``-bundle.tar`` file other than through make-bundle.sh."""
    return [
        line.strip()
        for line in text.splitlines()
        if "-bundle.tar" in line and MAKE_BUNDLE not in line and _REWRITES.search(line.strip())
    ]
