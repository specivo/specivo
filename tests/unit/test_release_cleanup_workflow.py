"""The release workflow's cleanup-on-failure job only deletes an untagged digest.

Actions cannot run here, so these tests read release.yml and the cleanup script
and check the rules that matter: the job runs only after a successful push and a
later failure or cancellation, it sees no untrusted input, it holds only the
write permission it needs, and the script refuses to delete a tagged digest.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
SCRIPT = ROOT / "scripts" / "delete-untagged-digest.sh"
JOB = "cleanup-on-failure"
# Every job that runs after push-by-digest, so the cleanup waits for all of them.
LATER_JOBS = {"rescan-digest", "sbom", "sign", "publish-tags", "create-release"}


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


@pytest.fixture(scope="module")
def job(workflow: dict) -> dict:
    return workflow["jobs"][JOB]


def _run_scripts(job: dict) -> list[str]:
    return [str(step["run"]) for step in job["steps"] if "run" in step]


def test_job_waits_for_every_job_after_the_push(job: dict) -> None:
    needs = set(job["needs"])
    assert {"build-layout", "push-by-digest"} <= needs
    assert LATER_JOBS <= needs


def test_job_runs_only_after_a_failure_or_cancellation_with_a_successful_push(job: dict) -> None:
    condition = job["if"]
    assert "failure()" in condition
    assert "cancelled()" in condition
    assert "needs.push-by-digest.result == 'success'" in condition


def test_no_other_job_depends_on_the_cleanup(workflow: dict) -> None:
    for name, other in workflow["jobs"].items():
        assert JOB not in other.get("needs", []), f"{name} must not wait for the cleanup"


def test_cleanup_failure_does_not_fail_the_run(job: dict) -> None:
    assert job["continue-on-error"] is True


def test_job_holds_only_read_and_package_write(job: dict) -> None:
    assert job["permissions"] == {"contents": "read", "packages": "write"}


def test_digest_comes_from_the_layout_job_through_env(job: dict) -> None:
    assert job["env"]["IMAGE_DIGEST"] == "${{ needs.build-layout.outputs.digest }}"


def test_run_scripts_take_no_expression_from_the_workflow(job: dict) -> None:
    for script in _run_scripts(job):
        assert "${{" not in script, "a run: script must read values from env:"


def test_cleanup_runs_the_script_and_checkout_does_not_keep_credentials(job: dict) -> None:
    runs = _run_scripts(job)
    assert runs == ["sh scripts/delete-untagged-digest.sh"]
    checkout = next(step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["persist-credentials"] is False


def test_job_keeps_the_docker_hub_secrets_out(job: dict) -> None:
    assert "DOCKERHUB" not in yaml.safe_dump(job)


def test_script_refuses_a_digest_that_is_not_sha256():
    text = SCRIPT.read_text()
    assert re.search(r"grep -Eq '\^sha256:\[0-9a-f\]\{64\}\$'", text)


def test_script_protects_tagged_digests_and_their_children():
    text = SCRIPT.read_text()
    # A digest is protected when a version carries a tag, or a tagged index lists it.
    assert "metadata.container.tags" in text
    assert "imagetools inspect" in text
    assert 'grep -qx "$D" "$WORK/protected"' in text


def test_script_fails_on_an_unset_token_and_sets_errexit():
    text = SCRIPT.read_text()
    assert text.splitlines()[0] == "#!/bin/sh"
    assert "set -eu" in text
    assert "${GH_TOKEN:?" in text
