"""The rules of the Mirror issues panel in the browser: rows, errors, order, workflow gaps, a tried rule's words.

The modules run under Node; skipped when Node is not installed.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
JS = ROOT / "frontend" / "js"
RULES = JS / "lib" / "issue-mirror-rules.js"
PARTS = [
    JS / "components" / f"{name}.js" for name in ("project-issue-mirror", "issue-mirror-rules", "issue-mirror-trial")
]
PROJECTS = ROOT / "specivo" / "templates" / "themes" / "default" / "pages" / "projects"
DATA = PROJECTS / "_repository_issue_mirror_data.html"

STORED = [
    {"source": "label", "value": "bug", "target": "tracker", "target_id": 1},
    {"source": "label", "value": "ui", "target": "tag", "target_id": 7},
    {"source": "state", "value": "completed", "target": "status", "target_id": 5},
    {"source": "state", "value": "reopened", "target": "status", "target_id": 3},
]


def _run(module: Path, body: str, *args: Any) -> Any:
    """What *body* returns, with the module as ``m`` and *args* as ``a``."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = (
        "globalThis.window = globalThis; const m = await import(process.argv[1]);"
        "const a = JSON.parse(process.argv[2]);"
        "const name = (target, id) => ({ id, label: target + id, unknown: false });"
        f"const out = (() => {{ {body} }})(); process.stdout.write(JSON.stringify(out));"
    )
    result = subprocess.run(  # fixed scripts, arguments passed as data
        [node, "--input-type=module", "-e", script, module.as_uri(), json.dumps(args)],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return json.loads(result.stdout)


def test_stored_rules_survive_the_form() -> None:
    assert _run(RULES, "return m.ruleBlock(m.ruleRows(a[0], name));", STORED) == STORED


def test_a_row_left_blank_is_no_rule_and_a_half_filled_one_is_an_error() -> None:
    body = """
    const rows = [m.ruleRow('label:tracker'), m.ruleRow('label:tracker', 'bug'), m.ruleRow('state:status', '', 5)];
    const errors = m.ruleClientErrors(rows);
    return [m.ruleBlock(rows).length, errors[rows[1].key + '.target'], errors[rows[2].key + '.value'],
            Object.keys(errors).length];
    """
    assert _run(RULES, body) == [2, "errRuleTarget", "errRuleState", 2]


def test_a_server_error_lands_on_its_row_although_a_blank_one_was_left_out() -> None:
    body = """
    const rows = [m.ruleRow('label:tracker'), ...m.ruleRows(a[0], name)];
    const errors = m.ruleServerErrors(a[1], m.sentRows(rows), { ruleUnknownTarget: 'gone' });
    return Object.fromEntries(Object.entries(errors).map(([key, text]) => {
        const [id, part] = key.split('.');
        return [rows.findIndex((r) => r.key === Number(id)) + '.' + part, text];
    }));
    """
    refused = {
        "errors": [
            {
                "field": "settings.issue_mirror.rules.1.target_id",
                "message": "x",
                "details": {"reason": "unknown_target"},
            },
            {"field": "settings.issue_mirror.rules.0.value", "message": "Value error, too odd"},
            {"field": "settings.issue_mirror.rules.9.value", "message": "no such row"},
        ]
    }
    assert _run(RULES, body, STORED, refused) == {"2.target": "gone", "1.value": "too odd"}


@pytest.mark.parametrize(
    ("index", "step", "order"), [(1, -1, "bac"), (1, 1, "acb"), (0, -1, "abc"), (2, 1, "abc"), (-1, 1, "abc")]
)
def test_moving_a_rule(index: int, step: int, order: str) -> None:
    assert _run(RULES, "return m.moved(['a', 'b', 'c'], a[0], a[1]).join('');", index, step) == order


def test_a_label_is_listed_once_and_twenty_at_most() -> None:
    body = """
    const many = Array.from({ length: 20 }, (_, n) => 'l' + n);
    return [m.withLabel(['Bug'], ' bug '), m.withLabel(['Bug'], ' new '), m.withLabel([], ' '),
            m.withLabel(many, 'x').length];
    """
    assert _run(RULES, body) == [["Bug"], ["Bug", "new"], [], 20]


@pytest.mark.parametrize(
    ("moves", "gaps"),
    [
        ([[1, 5], [3, 5], [5, 3], [1, 3]], []),
        # Reopened on GitHub, the issue is in 3; closed again it goes to 5 from there. Closed as a
        # duplicate it keeps the first status, so it is reopened from that one.
        ([[1, 5], [3, 5], [5, 3]], [["reopened", [1], 3]]),
        ([[1, 5], [5, 3], [1, 3]], [["completed", [3], 5]]),
        # Done can be reached, but not from the status new issues start in.
        ([[3, 5], [5, 3], [1, 3]], [["completed", [1], 5]]),
        ([], [["completed", [1, 3], 5], ["reopened", [5, 1], 3]]),
    ],
)
def test_status_rules_the_workflow_refuses(moves: list[list[int]], gaps: list[Any]) -> None:
    body = """
    return m.workflowGaps(m.ruleRows(a[0], name), [1], { 1: { start: 1, moves: a[1] } })
        .map((gap) => [gap.row.value, gap.from, gap.to]);
    """
    assert _run(RULES, body, STORED, moves) == gaps


def test_no_workflow_rules_means_no_gaps_and_every_tracker_in_use_is_looked_at() -> None:
    body = """
    const rows = m.ruleRows(a[0], name);
    return [m.workflowGaps(rows, [1], null), m.trackersInUse(rows, '4'), m.trackersInUse(rows, '1')];
    """
    assert _run(RULES, body, STORED) == [[], [4, 1], [1]]


MSG = {
    "tryTitle": "{ref} is {key}",
    "tryNotKnown": "?",
    "tryByRule": "rule {n}",
    "tryDefault": "default",
    "tryRefused": "refused",
    "tryRule": "{n}: {result}",
    "ruleApplies": "used",
    "ruleOverruled": "overruled",
    "ruleMaybe": "maybe",
    "ruleOthers": "{count} others",
    "ruleUnknownTarget": "gone",
    "field_tracker": "Tracker",
    "field_priority": "Priority",
    "field_tags": "Tags",
    "part_labels": "labels",
    "filtered_bot": "a bot",
}


def test_a_guess_is_never_shown_as_a_value() -> None:
    answer = {
        "issue_key": "ACME-1",
        "ref": "acme/widgets#8",
        "unknown": ["labels"],
        "unsure": ["tracker", "tag"],
        "filtered": "bot",
        "rules": [
            {"index": 0, "matches": None, "applies": False, "problem": None},
            {"index": 1, "matches": True, "applies": True, "problem": None},
            {"index": 2, "matches": True, "applies": False, "problem": None},
            {"index": 3, "matches": True, "applies": False, "problem": "unknown_target"},
            {"index": 4, "matches": False, "applies": False, "problem": None},
        ],
        "values": [
            {"field": "tracker", "value": 1, "rule": None, "allowed": False},
            {"field": "priority", "value": 2, "rule": 1, "allowed": False},
        ],
        "tag_ids": [],
    }
    body = """
    const look = { rule: (n) => n + 1, tag: (id) => 't' + id, value: (field, id) => field + id };
    return m.trialView(a[0], look, a[1]);
    """
    view = _run(PARTS[2], body, answer, MSG)
    assert [(row["value"], row["because"], row["refused"]) for row in view["values"]] == [
        ("?", "", ""),
        ("priority2", "rule 2", "refused"),
        ("?", "", ""),
    ]
    assert [row["text"] for row in view["rules"]] == ["1: maybe", "2: used", "3: overruled", "4: gone", "1 others"]
    assert (view["unknown"], view["filtered"]) == ("labels", "a bot")


def test_a_save_starts_from_the_settings_the_form_was_filled_from() -> None:
    """Rules saved elsewhere, seen by this page meanwhile, do not make the open form current."""
    body = """
    const loaded = { settings: { issue_mirror: { rules: [] } }, version: 'v1', block: { rules: [] } };
    const mine = { settings: { issue_mirror: { rules: [] }, commands_enabled: true }, settings_version: 'v2' };
    const theirs = { settings: { issue_mirror: { rules: [1] } }, settings_version: 'v3' };
    return [m.savedFrom(mine, loaded).version, m.savedFrom(theirs, loaded).version];
    """
    assert _run(PARTS[0], body) == ["v2", "v1"]


def test_the_order_of_the_keys_is_no_difference() -> None:
    """The page's own data has them sorted, an answer of the API in the order of the schema."""
    body = """
    const block = m.mirrorBlock({ ...a[0] }, null);
    const sorted = (v) => Array.isArray(v) ? v.map(sorted) : v && typeof v === 'object'
        ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, sorted(v[k])])) : v;
    const loaded = { settings: { issue_mirror: sorted(block) }, version: 'v1', block: sorted(block) };
    if (JSON.stringify(block) === JSON.stringify(sorted(block))) throw new Error('nothing to tell apart');
    return m.savedFrom({ settings: { issue_mirror: block }, settings_version: 'v2' }, loaded).version;
    """
    form = {
        "enabled": True,
        "tracker_id": "3",
        "assignee": None,
        "private": False,
        "notify": [],
        "rules": [],
        "milestones": False,
        "filters": {"with_labels": ["a"], "without_labels": [], "skip_bots": False},
    }
    assert _run(PARTS[0], body, form) == "v2"


@pytest.mark.parametrize("prefix", ["settings.", ""])
def test_errors_of_a_save_and_of_a_trial_are_both_read(prefix: str) -> None:
    refused = {"errors": [{"field": f"{prefix}issue_mirror.rules.0.value", "message": "too odd"}]}
    body = "return Object.values(m.ruleServerErrors(a[0], m.sentRows(m.ruleRows(a[1], name)), {}));"
    assert _run(RULES, body, refused, STORED) == ["too odd"]
    assert _run(PARTS[0], "return m.mirrorErrorField(a[0]);", f"{prefix}issue_mirror.tracker_id") == "tracker_id"
    assert _run(PARTS[0], "return m.mirrorErrorField(a[0]);", "settings.fixing_status_id") == ""


@pytest.mark.parametrize(
    ("change", "other"),
    [
        ({}, False),
        ({"repo_full_name": "Acme/Widgets/"}, False),
        ({"repo_full_name": "acme/gadgets", "repo_url": "https://github.com/acme/gadgets"}, False),
        ({"repo_full_name": "acme/else"}, True),
        ({"repo_url": "https://git.example.com/acme/widgets"}, True),
        ({"provider": "gitlab"}, True),
    ],
)
def test_which_address_is_another_repository(change: dict[str, str], other: bool) -> None:
    saved = {
        "provider": "github",
        "repo_full_name": "acme/widgets",
        "repo_url": "https://github.com/acme/widgets",
        "reported_repo_name": "acme/gadgets",
    }
    module = JS / "lib" / "repo-url.js"
    assert _run(module, "return m.isOtherRepository(a[0], { ...a[0], ...a[1] });", saved, change) is other


def test_replacing_saved_settings_writes_back_no_address_or_role_nobody_touched() -> None:
    before = {
        "provider": "github",
        "repo_full_name": "acme/widgets",
        "repo_url": "https://github.com/acme/widgets",
        "automation_role_id": 4,
    }
    after = {
        **before,
        "repo_full_name": "acme/gadgets",
        "repo_url": "https://github.com/acme/gadgets",
        "automation_role_id": None,
    }
    form = {**before, "automation_role_id": "4", "scope": "project"}
    body = "return m.keepUntouched({ ...a[0], ...a[3] }, a[1], a[2]);"

    def kept(**typed: str) -> dict[str, str]:
        return _run(JS / "lib" / "repo-url.js", body, form, before, after, typed)

    assert kept() == {**after, "automation_role_id": "", "scope": "project"}
    assert kept(repo_full_name="acme/else")["repo_url"] == before["repo_url"]
    assert kept(automation_role_id="5")["automation_role_id"] == "5"


def test_every_message_the_panel_uses_is_on_the_page() -> None:
    known = set(re.findall(r'^    "(\w+)": _\(', DATA.read_text(), re.M))
    sources = "\n".join(path.read_text() for path in [*PARTS, RULES])
    used = set(re.findall(r"\bmsg\.(\w+)", sources)) | set(re.findall(r"_tellRules\('(\w+)'", sources))
    used |= set(re.findall(r"'((?:errRule|rule)[A-Z]\w+)'", sources))
    used |= set(re.findall(r"ruleLabel\('(\w+)'", (PROJECTS / "_repository_issue_mirror_rules.html").read_text()))
    used |= set(re.findall(r"'(labelAdded|labelKnown)'", sources))
    kinds = _run(RULES, "return [m.RULE_KINDS, m.STATES];")
    used |= {"kind_" + kind.replace(":", "_") for kind in kinds[0]} | {"state_" + state for state in kinds[1]}
    used |= {"value_" + kind.split(":")[0] for kind in kinds[0]} | {"target_" + kind.split(":")[1] for kind in kinds[0]}
    assert len(used) > 60
    assert used <= known
