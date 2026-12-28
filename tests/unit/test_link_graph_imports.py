"""Each link graph module can be the first one a process imports, as the rebuild command and the workers do."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

import specivo.services

pytestmark = pytest.mark.unit

SERVICES = Path(specivo.services.__file__).parent


def test_every_graph_module_imports_on_its_own() -> None:
    modules = sorted(f"specivo.services.{path.stem}" for path in SERVICES.glob("entity_link*.py"))
    modules += ["specivo.services.conversation_lookup", "specivo.services.conversation_quotes"]
    script = (
        "import importlib, sys\n"
        "for name in sys.argv[1:]:\n"
        "    for loaded in [m for m in sys.modules if m.startswith('specivo.services')]:\n"
        "        del sys.modules[loaded]\n"
        "    importlib.import_module(name)\n"
    )
    done = subprocess.run([sys.executable, "-c", script, *modules], capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
