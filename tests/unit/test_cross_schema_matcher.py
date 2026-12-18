"""The statement matcher of the conversations boundary test: which schemas a statement names, and what is allowed."""

from __future__ import annotations

import pytest

from specivo.conversations.cross_schema_allowlist import ALLOWED, comment
from specivo.testing.cross_schema import tables_in, tags_in, violation

pytestmark = pytest.mark.unit

CORE = frozenset({"issues", "meetings", "passage_links", "external_participants", "users", "projects"})


@pytest.mark.parametrize(
    ("sql", "conv", "core"),
    [
        ("SELECT conv.passages.id FROM conv.passages WHERE conv.passages.kind = $1", {"passages"}, set()),
        ('SELECT "conv"."passages"."id" FROM "conv"."passages"', {"passages"}, set()),
        ("SELECT issues.id FROM issues JOIN conv.passages ON true", {"passages"}, {"issues"}),
        ("SELECT 1 FROM public.issues, conv.speakers AS s", {"speakers"}, {"issues"}),
        ('SELECT 1 FROM "issues" i, meetings m WHERE i.id = m.id', set(), {"issues", "meetings"}),
        # A bare name in a table position that is not a core table is not counted.
        ("SELECT * FROM generate_series(1, 3) AS g JOIN somewhere ON true", set(), set()),
        # A CTE that shadows a core table's name is not the table.
        (
            "WITH issues AS (SELECT conv.passages.id FROM conv.passages) SELECT * FROM issues",
            {"passages"},
            set(),
        ),
        (
            "WITH x (a) AS MATERIALIZED (SELECT 1) SELECT * FROM x JOIN meetings ON true",
            set(),
            {"meetings"},
        ),
        # A quoted name keeps its case: "Issues" is not issues.
        ('SELECT 1 FROM "Issues"', set(), set()),
        # Names in strings and comments are not tables.
        ("SELECT 'FROM issues' AS t /* JOIN meetings */ FROM conv.passages -- , users", {"passages"}, set()),
        ("UPDATE passage_links SET span_start = 1 FROM conv.passages WHERE true", {"passages"}, {"passage_links"}),
        ("DELETE FROM passage_links USING conv.passages WHERE true", {"passages"}, {"passage_links"}),
        ("INSERT INTO conv.speakers (label) SELECT login FROM users", {"speakers"}, {"users"}),
        # A subquery's FROM list and the outer one each count.
        (
            "SELECT * FROM (SELECT 1 FROM issues, projects) AS a, conv.passages WHERE a.x IN (SELECT 1 FROM users)",
            {"passages"},
            {"issues", "projects", "users"},
        ),
        # After JOIN ... ON ..., a comma still lists a table of the FROM.
        (
            "SELECT 1 FROM conv.passages JOIN conv.speakers ON conv.speakers.id = conv.passages.speaker_id, issues "
            "WHERE issues.id = 1",
            {"passages", "speakers"},
            {"issues"},
        ),
        # Columns named like a table are not tables.
        ("SELECT conv.passages.id AS issues FROM conv.passages ORDER BY issues", {"passages"}, set()),
    ],
)
def test_tables_in(sql: str, conv: set[str], core: set[str]) -> None:
    assert tables_in(sql, CORE) == (conv, core)


def test_tags_are_read_from_comments() -> None:
    sql = f"SELECT {comment('passage_link_order')} 1 FROM passage_links JOIN conv.passages ON true"
    assert tags_in(sql) == {"passage_link_order"}


def test_a_join_of_both_schemas_needs_a_listed_tag() -> None:
    plain = "SELECT 1 FROM conv.passages JOIN issues ON issues.id = 1"
    assert violation(plain, CORE) is not None
    assert violation("SELECT /* conv-join:made_up */ 1 FROM conv.passages JOIN issues ON true", CORE) is not None


def test_a_tag_allows_only_its_own_conv_tables_and_core_partner() -> None:
    tag = comment("passage_link_order")
    links = "(SELECT passage_links.excerpt_id FROM passage_links) AS links"
    assert violation(f"SELECT {tag} 1 FROM {links} JOIN conv.passages ON true", CORE) is None
    # Another conv table than the entry allows.
    assert violation(f"SELECT {tag} 1 FROM {links} JOIN conv.speakers ON true", CORE) is not None
    # The tag copied onto a statement that joins passages to issues instead of links.
    issues = "(SELECT issues.id FROM issues) AS links"
    assert violation(f"SELECT {tag} 1 FROM {issues} JOIN conv.passages ON true", CORE) is not None


def test_a_tag_does_not_allow_a_core_table_joined_in_its_own_select() -> None:
    tag = comment("passage_link_order")
    links = "(SELECT passage_links.id, passage_links.excerpt_id FROM passage_links JOIN meetings ON true) AS links"
    allowed = f"SELECT {tag} links.id FROM {links} JOIN conv.passages ON conv.passages.id = links.excerpt_id"
    assert violation(allowed, CORE) is None
    # The review's case: a tag at the top, and another core table joined beside the conv one.
    joined = f"SELECT {tag} 1 FROM passage_links JOIN conv.passages ON true JOIN issues ON true"
    assert violation(joined, CORE) is not None
    # A conv table outside the tagged select is not covered by the tag.
    outside = f"SELECT * FROM ({allowed}) AS q JOIN conv.speakers ON true JOIN issues ON true"
    assert violation(outside, CORE) is not None
    # A wrapper that counts the tagged select is fine.
    assert violation(f"SELECT count(*) FROM ({allowed}) AS anon_1", CORE) is None


def test_the_select_around_a_tagged_one_joins_only_the_core_tables_it_declares() -> None:
    tag = comment("passage_link_order")
    links = "(SELECT passage_links.id, passage_links.excerpt_id FROM passage_links) AS links"
    tagged = f"SELECT {tag} links.id FROM {links} JOIN conv.passages ON conv.passages.id = links.excerpt_id"
    # The gap: the tagged select is clean, but the select around it carries its conv rows to issues.
    assert violation(f"SELECT * FROM ({tagged}) AS q JOIN issues ON issues.id = q.id", CORE) is not None
    assert violation(f"SELECT * FROM issues, ({tagged}) AS q WHERE issues.id = q.id", CORE) is not None
    # The declared partner around it is fine, and so are grouping parentheses on the way.
    assert violation(f"SELECT * FROM ({tagged}) AS q JOIN passage_links ON passage_links.id = q.id", CORE) is None
    participant = comment("external_participant_use")
    exists = f"EXISTS (SELECT {participant} conv.speakers.id FROM conv.speakers WHERE conv.speakers.id = 1)"
    where = f"SELECT 1 FROM external_participants WHERE (true OR ({exists}))"
    assert violation(where, CORE) is None
    # Other core tables in sibling subqueries of the same WHERE stay allowed; beside it in FROM they are not.
    other = "EXISTS (SELECT 1 FROM meetings JOIN users ON true)"
    sibling = f"SELECT 1 FROM external_participants WHERE {other} OR {exists}"
    assert violation(sibling, CORE) is None
    assert violation(f"SELECT 1 FROM external_participants JOIN users ON true WHERE {exists}", CORE) is not None


def test_one_schema_alone_is_fine() -> None:
    assert violation("SELECT 1 FROM conv.passages JOIN conv.speakers ON true", CORE) is None
    assert violation("SELECT 1 FROM issues JOIN meetings ON true", CORE) is None


def test_the_allow_list_is_short_and_every_entry_says_why_and_its_later_form() -> None:
    assert len(ALLOWED) <= 3
    for name, entry in ALLOWED.items():
        assert entry.conv_tables and entry.core_tables, name
        assert entry.reason.strip() and entry.later.strip(), name
    with pytest.raises(KeyError):
        comment("not_listed")


def test_the_test_read_comment_is_used_only_by_test_helpers() -> None:
    """Product code that put the helper's opt-out comment in a statement would pass the guard unseen."""
    from pathlib import Path

    import specivo
    from specivo.testing import cross_schema_guard

    package = Path(specivo.__file__).parent
    marker = cross_schema_guard.TEST_READ.strip("/* ")
    users = [
        path.relative_to(package).as_posix()
        for path in package.rglob("*")
        if path.is_file()
        and path.suffix in (".py", ".sql", ".html", ".txt", ".md")
        and "testing" not in path.relative_to(package).parts[:1]
        and (
            marker in path.read_text(encoding="utf-8", errors="ignore")
            or "TEST_READ" in path.read_text(encoding="utf-8", errors="ignore")
        )
    ]
    assert users == []


def test_the_guard_cannot_be_switched_off_on_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo.testing import cross_schema_guard

    monkeypatch.setenv(cross_schema_guard.ENV_SWITCH, "0")
    monkeypatch.delenv("CI", raising=False)
    assert cross_schema_guard.enabled() is False
    monkeypatch.setenv("CI", "true")
    with pytest.raises(RuntimeError, match="CI runs with the guard"):
        cross_schema_guard.enabled()
    monkeypatch.setenv(cross_schema_guard.ENV_SWITCH, "1")
    assert cross_schema_guard.enabled() is True


def test_every_soft_reference_column_has_an_index() -> None:
    """A core delete clears these columns by value (``forget_statements``): without an index it scans the table."""
    from specivo.conversations.services import soft_references

    unindexed = [
        f"{column.class_.__tablename__}.{column.key}"
        for kind in soft_references.KINDS
        for column in soft_references.every_column(kind)
        if not any(next(iter(index.columns)).name == column.key for index in column.class_.__table__.indexes)
    ]
    assert unindexed == []
