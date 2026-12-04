"""Run import-linter contracts from ``pyproject.toml`` on a throwaway package tree.

A test builds a small ``specivo`` tree in a temporary directory with the module
names the contracts use plus modules of its own (a deliberate violation, or a
look-alike that is not one), and runs the contracts, read from
``pyproject.toml`` as they are, against it.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
from collections.abc import Iterable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]


def contracts(names: Iterable[str]) -> list[dict[str, Any]]:
    """The contracts called *names*, in that order, as ``pyproject.toml`` has them."""
    wanted = list(names)
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["importlinter"]
    found = [c for c in config["contracts"] if c["name"] in wanted]
    assert sorted(c["name"] for c in found) == sorted(wanted)
    return sorted(found, key=lambda c: wanted.index(c["name"]))


def _modules(contract: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    for key in ("protected_modules", "allowed_importers", "source_modules", "forbidden_modules"):
        names.update(contract.get(key, []))
    return {n for n in names if "*" not in n}


def _write(tree: Path, module: str, body: str = "") -> None:
    parts = module.split(".")
    for i in range(1, len(parts) + 1):
        package = tree.joinpath(*parts[:i])
        package.mkdir(exist_ok=True)
        init = package / "__init__.py"
        if not init.exists():
            init.write_text("")
    if body:
        (tree.joinpath(*parts) / "__init__.py").write_text(body)


def _toml(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def lint(
    tmp_path: Path, names: Iterable[str], modules: dict[str, str], extra: Iterable[str] = ()
) -> subprocess.CompletedProcess[str]:
    """Run the contracts *names* on a tree with their modules, *extra* empty modules and *modules* (name to source)."""
    tree = tmp_path / "src"
    tree.mkdir()
    found = contracts(names)
    for module in set().union(*(_modules(c) for c in found)) | set(extra):
        _write(tree, module)
    for module, body in modules.items():
        _write(tree, module, body)
    lines = ['[tool.importlinter]\nroot_package = "specivo"\n']
    for contract in found:
        lines.append("[[tool.importlinter.contracts]]")
        for key, value in {**contract, "unmatched_ignore_imports_alerting": "none"}.items():
            lines.append(f"{key} = {_toml(value)}")
        lines.append("")
    config = tmp_path / "contracts.toml"
    config.write_text("\n".join(lines))
    linter = Path(sys.executable).with_name("lint-imports")
    env = {**os.environ, "PYTHONPATH": str(tree)}
    return subprocess.run(
        [str(linter), "--config", str(config), "--no-cache"],
        cwd=tree,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
