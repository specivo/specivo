"""The import contracts of the conversations boundary, run by import-linter on deliberately bad modules.

The two contracts are read from ``pyproject.toml`` as they are, and run
against a small package tree built in a temporary directory with the module
names the contracts use: a core module that imports a conversations service
breaks the first; a conversations module that imports a core service breaks
the second; the facade and the schemas pass. Also checked here: every
module of the package but the facade and the schemas is protected, the one
allowed import of ``specivo.models.user`` stays a type-checking import, and
only the conversations models live in schema ``conv``.
"""

from __future__ import annotations

import ast
import os
import pkgutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

import specivo.conversations
from specivo.models.base import Base

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
FACADE = {"specivo.conversations.api", "specivo.conversations.schemas"}
_NAMES = (
    "Core reaches conversations only through its facade and schemas",
    "Conversations do not depend on core services, core models or entry points",
)


def _contracts() -> list[dict[str, Any]]:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["importlinter"]
    found = [c for c in config["contracts"] if c["name"] in _NAMES]
    assert [c["name"] for c in found] == list(_NAMES)
    return found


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


def _lint(tmp_path: Path, modules: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the two contracts on a tree with the contracts' modules and *modules* (name to source)."""
    tree = tmp_path / "src"
    tree.mkdir()
    contracts = _contracts()
    for module in set().union(*(_modules(c) for c in contracts)) | {"specivo.models.base", "specivo.models.user"}:
        _write(tree, module)
    for module, body in modules.items():
        _write(tree, module, body)
    lines = ['[tool.importlinter]\nroot_package = "specivo"\n']
    for contract in contracts:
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


def _toml(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def test_the_facade_and_the_schemas_are_allowed(tmp_path: Path) -> None:
    result = _lint(
        tmp_path,
        {
            "specivo.services.meetings_feature": (
                "from specivo.conversations import api\nfrom specivo.conversations.schemas import x\n"
            ),
            "specivo.conversations.schemas.x": "",
            "specivo.conversations.services.reader": (
                "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from specivo.models.user import User\n"
            ),
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_core_module_importing_a_conversations_service_breaks_the_build(tmp_path: Path) -> None:
    result = _lint(
        tmp_path,
        {
            "specivo.conversations.services.speaker_service": "",
            "specivo.services.meetings_feature": "from specivo.conversations.services import speaker_service\n",
        },
    )
    assert result.returncode != 0
    assert "Core reaches conversations only through its facade and schemas BROKEN" in result.stdout, result.stdout


def test_a_conversations_module_importing_a_core_service_breaks_the_build(tmp_path: Path) -> None:
    result = _lint(
        tmp_path,
        {
            "specivo.services.issue_service": "",
            "specivo.conversations.services.reader": "from specivo.services import issue_service\n",
        },
    )
    assert result.returncode != 0
    assert "Conversations do not depend on core services, core models or entry points BROKEN" in result.stdout


def test_a_conversations_module_importing_a_core_model_breaks_the_build(tmp_path: Path) -> None:
    result = _lint(
        tmp_path,
        {
            "specivo.models.issue": "",
            "specivo.conversations.services.reader": "from specivo.models.issue import Issue\n",
        },
    )
    assert result.returncode != 0
    assert "Conversations do not depend on core services, core models or entry points BROKEN" in result.stdout


def test_every_module_of_the_package_but_the_facade_is_protected() -> None:
    protected = set(_contracts()[0]["protected_modules"])
    package = specivo.conversations
    for info in pkgutil.walk_packages(package.__path__, prefix=f"{package.__name__}."):
        name = info.name
        if any(name == f or name.startswith(f + ".") for f in FACADE):
            continue
        assert any(name == p or name.startswith(p + ".") for p in protected), f"{name} is not protected"


def _runtime_imports(tree: ast.Module) -> list[str]:
    """The modules *tree* imports outside ``if TYPE_CHECKING:`` blocks."""
    found: list[str] = []

    def visit(node: ast.AST, guarded: bool) -> None:
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            for child in node.orelse:
                visit(child, guarded)
            return
        if isinstance(node, ast.ImportFrom) and node.module and not guarded:
            found.extend([node.module, *(f"{node.module}.{a.name}" for a in node.names)])
        elif isinstance(node, ast.Import) and not guarded:
            found.extend(a.name for a in node.names)
        for child in ast.iter_child_nodes(node):
            visit(child, guarded)

    visit(tree, False)
    return found


def test_the_actor_type_is_imported_for_type_checking_only() -> None:
    package = Path(specivo.conversations.__file__).parent
    for path in sorted(package.rglob("*.py")):
        imports = _runtime_imports(ast.parse(path.read_text(), str(path)))
        assert "specivo.models.user" not in imports, f"{path}: runtime import of specivo.models.user"


def test_only_the_conversations_models_are_in_schema_conv() -> None:
    for mapper in Base.registry.mappers:
        table = mapper.local_table
        in_conv = getattr(table, "schema", None) == "conv"
        in_package = mapper.class_.__module__.startswith("specivo.conversations.models")
        assert in_conv == in_package, f"{mapper.class_.__module__}.{mapper.class_.__name__} ({table})"
    conv_tables = {t.name for t in Base.metadata.tables.values() if t.schema == "conv"}
    assert {"conversations", "passages", "speakers"} <= conv_tables
