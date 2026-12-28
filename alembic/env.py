"""Alembic environment with async engine support."""

import asyncio
import re
from logging.config import fileConfig

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import context
from specivo.core.config import get_settings
from specivo.models.base import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)
    # A failed migration's error can repeat a row (a passage's text): redact it like the app does.
    from specivo.core.logging import install_feed_token_redaction

    install_feed_token_redaction()

target_metadata = Base.metadata

#: Objects that only migrations manage, with no model: autogenerate must neither drop them
#: nor report them. Keyed by object type; columns are ``table.column``.
_MIGRATION_ONLY: dict[str, frozenset[str]] = {
    # Rows a data migration changed, kept for its downgrade.
    "table": frozenset({"relation_history_fix_0107"}),
    # Full-text vectors filled by triggers (see the FTS migrations) and read only by
    # raw SQL in the search services: mapping them would load them with every issue
    # and wiki page.
    "column": frozenset({"issues.search_vector", "wiki_contents.search_vector"}),
    # The HNSW index of each embedding model is on its partition of the vector tables,
    # which the partition filter below skips with its indexes. Those of the conversation
    # embeddings are on the partitioned table (``_MODEL_INDEX`` below).
    "index": frozenset({"ix_issues_search_gin", "ix_wiki_contents_search_gin_current"}),
}

#: The HNSW index of an embedding model on ``conv.passage_embeddings``, made by the application.
_MODEL_INDEX = re.compile(r"ix_passage_embeddings_m\d+_hnsw")

#: The schemas the models live in: the core and the conversations (``specivo.conversations``).
_SCHEMAS = frozenset({"public", "conv"})

#: Partitions of a partitioned table (``security_audit_logs_2026_03``, ``conv.passages_meeting``,
#: ``conv.passages_meeting_2026_12``, ``..._default``), as ``(schema, name)``. The partition task
#: and the migrations create them; the model maps only the parent.
_PARTITIONS_SQL = text(
    "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.relispartition AND c.relkind IN ('r', 'p') AND n.nspname = ANY(:schemas)"
).bindparams(schemas=sorted(_SCHEMAS))


def _inherited_foreign_key(obj, type_) -> bool:
    """A foreign key PostgreSQL adds per partition of a referenced partitioned table (``<name>_1``, ...)."""
    if type_ != "foreign_key_constraint" or obj.name is None:
        return False
    stem, _sep, suffix = obj.name.rpartition("_")
    return suffix.isdigit() and any(fk.name == stem for fk in obj.parent.foreign_key_constraints if fk is not obj)


def _include_object(obj, name, type_, reflected, compare_to) -> bool:
    if not (reflected and compare_to is None):
        return True
    if _inherited_foreign_key(obj, type_):
        return False
    if type_ == "column":
        name = f"{obj.table.name}.{name}"
    if type_ == "index" and _MODEL_INDEX.fullmatch(name):
        return False
    return name not in _MIGRATION_ONLY.get(type_, frozenset())


def _name_filter(partitions: frozenset[tuple[str, str]]):
    """Only the model schemas; skip partition tables before reflection, so neither they nor their indexes count."""

    def include_name(name, type_, parent_names) -> bool:
        if type_ == "schema":
            return name is None or name in _SCHEMAS
        if type_ == "table":
            return (parent_names.get("schema_name") or "public", name) not in partitions
        return True

    return include_name


def _sync_url(url: str) -> str:
    """Return a synchronous DB URL for offline DDL rendering.

    asyncpg cannot be used in offline mode (it requires an event loop and a
    live connection). We swap the driver to psycopg2 purely for SQL
    generation — no actual connection is made in offline mode.
    """
    return url.replace("postgresql+asyncpg://", "postgresql+psycopg2://")


def run_migrations_offline() -> None:
    """Generate SQL script without connecting to the database."""
    url = _sync_url(get_settings().database_url)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        include_object=_include_object,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    partitions = frozenset((schema, name) for schema, name in connection.execute(_PARTITIONS_SQL))
    # End the transaction the query opened: Alembic must open its own, or it would
    # run the migrations inside this one and never commit them.
    connection.commit()
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_name=_name_filter(partitions),
        include_object=_include_object,
        include_schemas=True,
        # Include schema comparison for new column types/constraints
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    """Run migrations against a live database using asyncpg."""
    engine = create_async_engine(get_settings().database_url)
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
