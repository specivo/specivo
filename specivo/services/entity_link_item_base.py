"""What every item type of the link graph is made of: :class:`ItemType`, and :class:`NumberedType` for
the types numbered per project (``meeting:ACME/12``, ``decision:ACME/12``, ``chat:ACME/12``).

The types themselves and their registry are in ``entity_link_types``.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, override

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.user import User
from specivo.services.entity_link_refs import MALFORMED, PROJECT_KEY_RE, RefError, parse_number

if TYPE_CHECKING:
    from specivo.services.entity_link_model import LinkNode, NodeKey


class VisibilityReader(Protocol):
    """What a handler needs of ``entity_link_reader.GraphReader``: the reader, and its cached answers."""

    session: AsyncSession
    user: User

    async def load(self, nodes: Iterable[NodeKey]) -> None: ...

    def visible(self, node: NodeKey) -> bool: ...


class ItemType:
    """One item type of the link graph; see the module docstring."""

    name: ClassVar[str]
    # The scheme of its refs (``wiki`` in ``wiki:ACME/slug``); None for an issue, which has none.
    scheme: ClassVar[str | None] = None
    # Read again on the next hop of a walk (a chat: ``entity_link_walk.expands``), and stepped through by a path.
    expands: ClassVar[bool] = False
    # The ``result_type`` of a search hit of this type, if search returns it.
    search_result_type: ClassVar[str | None] = None
    # Can be the root of a read (``resolve_root``); the other types are not found there.
    rootable: ClassVar[bool] = False
    # Ids of this Python type are shown without a check and described elsewhere (a hand-entered SHA).
    unchecked_id: ClassVar[type | None] = None
    # The anchors a ref of this type may carry (``entity_link_refs.ANCHOR_*``).
    anchor_kinds: ClassVar[frozenset[str]] = frozenset()

    def parse_body(self, rest: str) -> tuple[str | None, Any]:
        """``(project key, key)`` of the body after the scheme; ``RefError`` when malformed."""
        try:
            return None, self._parse_rest(rest.strip())
        except RefError:
            raise
        except ValueError as exc:
            raise RefError(MALFORMED, str(exc)) from None

    def format_body(self, project_key: str | None, key: Any) -> str:  # noqa: ARG002 - the types without a key
        """The body after the scheme: the inverse of :meth:`parse_body`."""
        return str(key)

    def parse_ref(self, ref: str) -> Any | None:
        """What *ref* names if it is of this type; None if it is not; ValueError if malformed."""
        scheme, sep, rest = ref.partition(":")
        if not sep or scheme.strip().lower() != self.scheme:
            return None
        return self._parse_rest(rest.strip())

    def _parse_rest(self, rest: str) -> Any:
        raise NotImplementedError

    async def resolve(self, session: AsyncSession, user: User, ref: str, parsed: Any) -> NodeKey:
        """The node *parsed* (from *ref*) names, if *user* may see it; only a ``rootable`` type has one."""
        raise NotImplementedError

    def needs_no_check(self, node_id: Any) -> bool:
        """A node shown without a visibility check or a description here (a hand-entered commit SHA)."""
        return self.unchecked_id is not None and isinstance(node_id, self.unchecked_id)

    async def load_visible(self, reader: VisibilityReader, ids: set[Any]) -> set[Any]:
        """The ids of *ids* that the reader may see."""
        raise NotImplementedError

    async def describe(self, session: AsyncSession, ids: set[Any]) -> dict[NodeKey, LinkNode]:
        """The display data of *ids*; an id that no longer exists is left out."""
        raise NotImplementedError


class NumberedType(ItemType):
    """A type numbered per project: ``<scheme>:KEY/<number>``."""

    @override
    def _parse_rest(self, rest: str) -> tuple[str, int]:
        what = f"A {self.scheme}"
        project_key, number = keyed_body(rest, f"{what} ref is {self.scheme}:KEY/<number>, e.g. {self.scheme}:ACME/12")
        return project_key, parse_number(number.strip(), f"{what} number")

    @override
    def parse_body(self, rest: str) -> tuple[str | None, Any]:
        """``ACME/12`` gives ``("ACME", 12)``."""
        return self._parse_rest(rest.strip())

    @override
    def format_body(self, project_key: str | None, key: Any) -> str:
        return f"{(project_key or '').upper()}/{key}"


def keyed_body(rest: str, message: str) -> tuple[str, str]:
    """``("ACME", "<rest>")`` of ``ACME/<rest>``, the key in upper case; ``RefError`` without a key."""
    project_key, sep, tail = rest.strip().partition("/")
    project_key = project_key.strip()
    if not sep or PROJECT_KEY_RE.fullmatch(project_key) is None:
        raise RefError(MALFORMED, message)
    return project_key.upper(), tail
