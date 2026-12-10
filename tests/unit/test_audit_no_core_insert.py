"""Guard: audit rows are inserted through the ORM, so the tests' own-row tracker sees every one.

``only_own_audit_rows()`` / ``own_audit_row_ids()`` see only rows inserted through the ORM. A Core
or bulk insert on ``security_audit_logs`` would make a negative check ("no row was written") pass
for the wrong reason. This is a static check on ``specivo/``: it catches a direct ``insert()`` /
bulk call that names the model or its table (also through an import alias or ``.__table__.insert()``)
and a literal ``INSERT INTO`` / ``COPY`` string. It cannot see a table name built at run time; the
runtime guard in ``tests/integration/test_audit_row_tracking.py`` covers the real write paths.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

import specivo

SOURCE_ROOT = Path(specivo.__file__).parent

_INSERT_CALLS = {"insert", "pg_insert", "bulk_insert_mappings", "bulk_save_objects", "copy_records_to_table"}
_RAW_SQL = re.compile(r"\b(insert\s+into|copy)\s+(only\s+)?(\w+\.)?\"?security_audit_logs", re.IGNORECASE)


def _aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Local names bound to an insert function, and to the model, by ``import ... as`` / assignment."""
    inserts, models = set(_INSERT_CALLS), {"SecurityAuditLog"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in _INSERT_CALLS and alias.asname:
                    inserts.add(alias.asname)
                if alias.name == "SecurityAuditLog" and alias.asname:
                    models.add(alias.asname)
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Name) and node.value.id in models:
            models.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return inserts, models


def _names(node: ast.AST, models: set[str]) -> bool:
    """True when *node* contains the model (or an alias) or a literal ``"security_audit_logs"``."""
    return any(
        (isinstance(n, ast.Name) and n.id in models)
        or (isinstance(n, ast.Attribute) and n.attr in models)
        or (isinstance(n, ast.Constant) and n.value == "security_audit_logs")
        for n in ast.walk(node)
    )


def _core_insert_problems(source: str) -> list[str]:
    """What in *source* writes to the audit table other than by adding model instances to a session."""
    tree = ast.parse(source)
    inserts, models = _aliases(tree)
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            args = [*node.args, *(kw.value for kw in node.keywords)]
            if name in inserts and any(_names(arg, models) for arg in args):
                problems.append(f"line {node.lineno}: {name}() on the audit table")
            elif name == "insert" and isinstance(func, ast.Attribute) and _names(func.value, models):
                problems.append(f"line {node.lineno}: .insert() on the audit table")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and _RAW_SQL.search(node.value):
            problems.append(f"line {node.lineno}: raw SQL insert into security_audit_logs")
    return problems


def test_no_core_or_bulk_insert_on_the_audit_table_in_the_app() -> None:
    found = {}
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        if "testing" in path.relative_to(SOURCE_ROOT).parts:
            continue
        problems = _core_insert_problems(path.read_text())
        if problems:
            found[str(path.relative_to(SOURCE_ROOT))] = problems
    assert not found, f"audit rows must be inserted through the ORM so tests can track them: {found}"


@pytest.mark.parametrize(
    "source",
    [
        "await s.execute(insert(SecurityAuditLog).values(a=1))",
        "pg_insert(SecurityAuditLog.__table__)",
        "SecurityAuditLog.__table__.insert().values(a=1)",
        "from sqlalchemy import insert as ins\nins(SecurityAuditLog)",
        "from m import SecurityAuditLog as A\ninsert(A)",
        "m = SecurityAuditLog\ninsert(m)",
        "s.bulk_insert_mappings(SecurityAuditLog, rows)",
        "await c.copy_records_to_table('security_audit_logs', records=r)",
        "insert(Base.metadata.tables['security_audit_logs'])",
        'await s.execute(text("INSERT INTO security_audit_logs (a) VALUES (1)"))',
        'await s.execute(text("insert into public.security_audit_logs (a) values (1)"))',
        'x = "COPY security_audit_logs FROM stdin"',
    ],
)
def test_the_static_check_catches_a_core_or_bulk_insert(source: str) -> None:
    assert _core_insert_problems(source)


def test_the_static_check_allows_orm_adds() -> None:
    assert _core_insert_problems("session.add(SecurityAuditLog(**fields))\ninsert(Other).values(a=1)") == []
