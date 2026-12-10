"""The ``@mcp.tool`` wrappers, one module per domain.

Each module here registers its domain's tools (and resources) on
``specivo.mcp.app.mcp`` when it is imported. A wrapper declares the tool's
advertised form (``annotations``, ``summary``, ``params``, the ``Field``
descriptions and the docstring as its full help), opens the session with
``_get_session_and_user`` and calls the implementation in
``specivo.mcp.tools`` (or ``specivo.mcp.*_tools``).

``import_all`` imports every module of this package whose name does not start
with ``_`` (keep shared helpers in such a module); ``specivo.mcp.server``
calls it, so registration happens when the server module is imported.

Adding a tool means creating or editing one ``register/<domain>.py`` file:
nothing else has to list it. Its name also goes into the toolset table
(``specivo.mcp.toolsets``) and the annotation table
(``specivo.mcp.annotations``), as for every tool.
"""

from __future__ import annotations

import importlib
import pkgutil


def import_all() -> None:
    """Import every domain module of this package, registering its tools."""
    for name in domain_modules():
        importlib.import_module(f"{__name__}.{name}")


def domain_modules() -> list[str]:
    """The names of the domain modules of this package, sorted; ``_``-prefixed helpers are left out."""
    return sorted(info.name for info in pkgutil.iter_modules(__path__) if not info.name.startswith("_"))
