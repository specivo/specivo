"""The advisory lock namespaces: unique, ``int4``, and none defined outside the registry."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from specivo.core.lock_namespaces import LockNamespace
from specivo.services import concept_store, entity_link_service, link_graph_admin_service, link_suggestion_service

pytestmark = [pytest.mark.unit]

SOURCE = Path(__file__).resolve().parents[2] / "specivo"
INT4_MAX = 2**31 - 1


def test_every_namespace_has_its_own_value():
    values = [member.value for member in LockNamespace]
    assert len(values) == len(set(values))


def test_every_namespace_fits_the_first_int4_key():
    assert all(0 < member.value <= INT4_MAX for member in LockNamespace)


def test_link_rebuild_and_link_suggestions_no_longer_share_a_namespace():
    assert link_graph_admin_service.LINK_REBUILD_LOCK_NAMESPACE != link_suggestion_service._COMPUTE_LOCK_NAMESPACE


def test_the_modules_take_their_namespace_from_the_registry():
    used = {
        link_graph_admin_service.LINK_REBUILD_LOCK_NAMESPACE,
        link_suggestion_service._COMPUTE_LOCK_NAMESPACE,
        concept_store._GLOSSARY_LOCK,
        entity_link_service._LOCK_NAMESPACE,
        *entity_link_service._SOURCE_LOCK_NAMESPACES.values(),
    }
    assert used <= {member.value for member in LockNamespace}


#: A module-level name for an advisory lock class assigned a number literal (``FOO_LOCK_NAMESPACE = 0x5E50``).
_LITERAL_NAMESPACE = re.compile(
    r"^_?[A-Z_]*(?:LOCK_NAMESPACE|ADVISORY_NAMESPACE|_LOCK)S? *(?::[^=]+)?= *"
    r"\{?[^=\n]*\b(?:0x[0-9A-Fa-f_]+|\d[\d_]{3,})\b",
    re.MULTILINE,
)


def test_no_module_defines_a_namespace_outside_the_registry():
    offenders = [
        f"{path.relative_to(SOURCE.parent)}: {match.group(0)}"
        for path in SOURCE.rglob("*.py")
        if path.name != "lock_namespaces.py"
        for match in _LITERAL_NAMESPACE.finditer(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, "add the namespace to specivo.core.lock_namespaces.LockNamespace instead:\n" + "\n".join(
        offenders
    )
