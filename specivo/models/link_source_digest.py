"""What the stored links of a source were built from: a digest of its text, project and owner.

``EntityLinkService.rebuild_source`` writes one row per source it rebuilds (and
deletes it with a source that is gone). A full link graph rebuild compares the
digest of each source's current text with the stored one and skips the sources
whose text has not changed since their links were built, unless they hold an
unresolved link, whose target may exist by now (``entity_link_digest``).

Not a foreign key to the source tables: the rows are a cache. A row left behind
by a deleted source is harmless and is replaced when an id is rebuilt.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, LargeBinary, String, func
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base


class LinkSourceDigest(Base):
    """The digest a source's links were last built from."""

    __tablename__ = "link_source_digests"

    source_type: Mapped[str] = mapped_column(String(16), primary_key=True)
    source_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    digest: Mapped[bytes] = mapped_column(LargeBinary(16), nullable=False)
    built_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    def __repr__(self) -> str:
        return f"<LinkSourceDigest {self.source_type} {self.source_id}>"
