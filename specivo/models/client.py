"""Clients: the organisations projects work for.

A client works with any number of projects and a project serves any number of
clients (``client_projects``). ``dedicated`` says that the project exists for
that client alone, so all of its issues are the client's; a project has at most
one such client. A chat names its client in ``conv.conversations.client_id``
(an id without a foreign key), an external participant in
``external_participants.client_id``; both count only while the client is linked
to their project. A client is archived, never deleted, so its key is not reused.

``home_project_id`` is the one of its projects whose client managers may change
it. NULL once that project is deleted: then only administrators may.

Who sees and changes clients: ``specivo.services.client_access``.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, LockVersionMixin, TimestampMixin

NAME_MAX = 200
KEY_MAX = 64
NOTES_MAX = 20_000


class Client(Base, TimestampMixin, LockVersionMixin):
    """One client; see the module docstring."""

    __tablename__ = "clients"

    __table_args__ = (
        UniqueConstraint("key", name="uq_clients_key"),
        CheckConstraint("length(btrim(name)) > 0", name="ck_clients_name"),
        Index("uq_clients_name", func.lower(text("name")), unique=True),
        Index("ix_clients_home_project_id", "home_project_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(NAME_MAX), nullable=False)
    key: Mapped[str] = mapped_column(String(KEY_MAX), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    home_project_id: Mapped[int | None] = mapped_column(
        ForeignKey("projects.id", name="clients_home_project_id_fkey", ondelete="SET NULL"), nullable=True
    )

    def __repr__(self) -> str:
        return f"<Client id={self.id} key={self.key!r}>"


class ClientProject(Base):
    """A project the client is worked for in."""

    __tablename__ = "client_projects"

    __table_args__ = (
        Index("ix_client_projects_project_id", "project_id"),
        Index("uq_client_projects_dedicated", "project_id", unique=True, postgresql_where=text("dedicated")),
    )

    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    dedicated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
