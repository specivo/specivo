"""Several quotes of one meeting or chat are one link of the drawn graph, with their number.

The module runs under Node; skipped when Node is not installed.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
MODULE = FRONTEND / "js" / "modules" / "link-graph-data.js"
ESBUILD = FRONTEND / "node_modules" / "esbuild"


def _merged(*edges: dict[str, Any]) -> list[dict[str, Any]]:
    """The links the graph keeps of *edges*: kind, link type, quote text and who added them."""
    node = shutil.which("node")
    if node is None or not ESBUILD.exists():
        pytest.skip("node or esbuild is not installed")
    script = """
        const { createRequire } = await import('node:module');
        const esbuild = createRequire(process.argv[2])('esbuild');
        const built = await esbuild.build({
            entryPoints: [process.argv[1]], bundle: true, format: 'esm', write: false,
        });
        globalThis.window = globalThis;
        const m = await import('data:text/javascript,' + encodeURIComponent(built.outputFiles[0].text));
        const kept = new Map();
        for (const edge of JSON.parse(process.argv[3])) {
            const known = kept.get(m.edgeKey(edge));
            if (known) m.addQuote(known, edge); else kept.set(m.edgeKey(edge), m.newEdge(edge));
        }
        const msg = () => '%(count)s quotes';
        process.stdout.write(JSON.stringify([...kept.values()].map((edge) => ({
            kind: edge.kind, label: edge.label, quotes: m.quotesText(msg, edge),
            by: edge.provenance && edge.provenance.by,
        }))));
    """
    done = subprocess.run(  # a fixed script, arguments passed as data
        [node, "--input-type=module", "-e", script, str(MODULE), str(FRONTEND / "package.json"), json.dumps(edges)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _quote(number: int, by: str = "Dana Wong", **fields: Any) -> dict[str, Any]:
    return {
        "id": f"passage_link:{number}",
        "source": "ACME-1",
        "target": "chat:ACME/7",
        "kind": "discussed_in",
        "label": "discussed",
        "provenance": {"origin": "person", "by": by},
        **fields,
    }


def test_quotes_of_one_kind_and_link_type_are_one_link_with_their_number() -> None:
    found = _merged(_quote(1), _quote(2), _quote(3, label="action_for"), _quote(4, kind="requested_in"), _quote(2))
    assert [(edge["label"], edge["kind"], edge["quotes"]) for edge in found] == [
        ("discussed", "discussed_in", "2 quotes"),
        ("action_for", "discussed_in", ""),
        ("discussed", "requested_in", ""),
    ]


def test_who_added_them_shows_only_when_it_is_the_same_for_all() -> None:
    assert [edge["by"] for edge in _merged(_quote(1), _quote(2))] == ["Dana Wong"]
    assert [edge["by"] for edge in _merged(_quote(1), _quote(2, by="Alex Kim"), _quote(3))] == [None]


def test_other_links_with_an_id_stay_apart() -> None:
    decision = {"source": "decision:ACME/1", "target": "ACME-1", "kind": "decision_link"}
    found = _merged({**decision, "id": "decision_link:1"}, {**decision, "id": "decision_link:2"})
    assert len(found) == 2
