"""Every function that writes or locks a setting row takes the settings write lock first.

Writers queue on one advisory lock before they lock any row of the settings
table, so two transactions never lock setting rows in opposite orders (see
``settings_service.lock_settings_writes``). A function that inserts, updates,
deletes or ``FOR UPDATE``-locks a ``Setting`` row must call
``lock_settings_writes`` (or the helpers that do) itself.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).parents[2] / "specivo"
#: The module that defines the lock and the helpers.
EXEMPT = {ROOT / "services" / "settings_service.py"}
LOCKING_CALLS = {"lock_settings_writes", "upsert_settings", "set_many"}
WRITE_CALLS = {"insert", "pg_insert", "update", "delete"}


def _name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _writes_settings(function: ast.AST) -> bool:
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        name = _name(node.func)
        first = node.args[0] if node.args else None
        if name in WRITE_CALLS and first is not None and _name(first) == "Setting":
            return True
        if name == "Setting":
            return True
        if name == "with_for_update" and "Setting" in {_name(n) for n in ast.walk(node) if isinstance(n, ast.expr)}:
            return True
    return False


def _takes_the_lock(function: ast.AST) -> bool:
    return any(isinstance(node, ast.Call) and _name(node.func) in LOCKING_CALLS for node in ast.walk(function))


def _offenders() -> list[str]:
    found = []
    for path in sorted(ROOT.rglob("*.py")):
        if path in EXEMPT or "migrations" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
        found += [
            f"{path.relative_to(ROOT.parent)}:{node.lineno} {node.name}"
            for node in functions
            if _writes_settings(node) and not _takes_the_lock(node)
        ]
    return found


def test_every_setting_writer_takes_the_settings_write_lock() -> None:
    assert _offenders() == []


def test_the_check_sees_a_writer_without_the_lock() -> None:
    source = (
        "async def save(session):\n"
        "    await session.execute(insert(Setting).values(key='k', value='v'))\n"
        "async def save_locked(session):\n"
        "    await lock_settings_writes(session)\n"
        "    await session.execute(update(Setting).values(value='v'))\n"
    )
    unlocked, locked = ast.parse(source).body
    assert _writes_settings(unlocked) and not _takes_the_lock(unlocked)
    assert _writes_settings(locked) and _takes_the_lock(locked)
