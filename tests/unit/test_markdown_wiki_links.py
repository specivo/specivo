"""``[[Page]]`` wiki links are made by the Markdown parser, never by rewriting the source.

So whatever the renderer shows as code (fenced, indented or inline) or passes
through as a raw HTML block keeps its brackets as written, and every link form
written in ordinary text renders as it did when the source was rewritten.
"""

from __future__ import annotations

import pytest

from specivo.services.markdown_service import render_wiki_markdown

pytestmark = pytest.mark.unit

REL = 'rel="noopener noreferrer"'


def render(text: str, project_key: str = "ACME", known: set[str] | None = None) -> str:
    return str(render_wiki_markdown(text, project_key=project_key, known_issue_refs=known))


def link(slug: str, text: str, project_key: str = "ACME") -> str:
    return f'<a href="/projects/{project_key}/wiki/{slug}/" {REL}>{text}</a>'


def assert_not_linked(html: str) -> None:
    assert "/wiki/" not in html
    assert "[[Home Page]]" in html


# ---------------------------------------------------------------------------
# Code and raw HTML keep their brackets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "```\n[[Home Page]]\n```",
        "~~~\n[[Home Page]]\n~~~",
        "```python\nx = '[[Home Page]]'\n```",
        "````\n```\n[[Home Page]]\n````",
    ],
    ids=["backticks", "tildes", "info-string", "longer-fence"],
)
def test_link_in_fenced_code_is_left_as_written(text):
    assert_not_linked(render(text))


def test_link_in_indented_code_is_left_as_written():
    assert_not_linked(render("Example:\n\n    see [[Home Page]] here\n"))


@pytest.mark.parametrize(
    "text",
    ["Write `[[Home Page]]` to link", "Write ``a ` [[Home Page]]`` to link"],
    ids=["single-backticks", "double-backticks"],
)
def test_link_in_inline_code_is_left_as_written(text):
    html = render(text)
    assert_not_linked(html)
    assert "<code>" in html


def test_link_in_raw_html_block_is_left_as_written():
    html = render('<div class="note">\n[[Home Page]]\n</div>\n\nAfter.')
    assert_not_linked(html)


def test_text_beside_code_is_still_linked():
    html = render("Use `[[Home Page]]` to link [[Home Page]].")
    assert html.count("/wiki/home-page/") == 1
    assert "<code>[[Home Page]]</code>" in html


def test_issue_key_in_code_and_link_in_text_render_together():
    html = render("```\n[[Home Page]] ACME-1\n```\n\n[[Home Page]] and ACME-1")
    assert html.count("/wiki/home-page/") == 1
    assert html.count("/issue/ACME-1/") == 1


# ---------------------------------------------------------------------------
# Every link form renders as before
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("See [[Home]] now.", f"<p>See {link('home', 'Home')} now.</p>"),
        ("[[Getting Started]]", f"<p>{link('getting-started', 'Getting Started')}</p>"),
        ("[[Getting Started|the guide]]", f"<p>{link('getting-started', 'the guide')}</p>"),
        # A project prefix and an anchor are part of the title, as before.
        ("[[PROJ:Page]]", f"<p>{link('projpage', 'PROJ:Page')}</p>"),
        ("[[Page#Section]]", f"<p>{link('pagesection', 'Page#Section')}</p>"),
        ("[[Page#Section|label]]", f"<p>{link('pagesection', 'label')}</p>"),
        ("[[my_page_name]]", f"<p>{link('my-page-name', 'my_page_name')}</p>"),
        ("[[ Spaced  ]]", f"<p>{link('spaced', 'Spaced')}</p>"),
        ("[[Über Seite]]", f"<p>{link('ber-seite', 'Über Seite')}</p>"),
        ("[[!!!]]", f"<p>{link('', '!!!')}</p>"),
        ("[[x|y|z]]", f"<p>{link('x', 'y|z')}</p>"),
        ("[[A]][[B]]", f"<p>{link('a', 'A')}{link('b', 'B')}</p>"),
        ("[[Page]](tail)", f"<p>{link('page', 'Page')}(tail)</p>"),
        # Labels: emphasis renders, markup is shown as written.
        ("[[Page|*bold* label]]", f"<p>{link('page', '<em>bold</em> label')}</p>"),
        ("[[Page|a & b]]", f"<p>{link('page', 'a &amp; b')}</p>"),
        ("[[a<b>c]]", f"<p>{link('abc', 'a&lt;b&gt;c')}</p>"),
        ("[[Page|<script>x</script>]]", f"<p>{link('page', '&lt;script&gt;x&lt;/script&gt;')}</p>"),
        # Escapes hold in the label and the slug is made from what was written.
        ("[[a\\_b]]", f"<p>{link('a-b', 'a_b')}</p>"),
        ("[[a\\b]]", f"<p>{link('ab', 'a\\b')}</p>"),
        # Escaped brackets, an empty label and an unclosed link are not links.
        ("\\[\\[Not]]", "<p>[[Not]]</p>"),
        ("[[Page|]]", "<p>[[Page|]]</p>"),
        ("text [[unclosed", "<p>text [[unclosed</p>"),
    ],
)
def test_link_forms_render_as_before(text, expected):
    assert render(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("**[[Bold Page]]**", f"<strong>{link('bold-page', 'Bold Page')}</strong>"),
        ("- [[List Item]]\n- two", f"<li>{link('list-item', 'List Item')}</li>"),
        ("| a | b |\n|---|---|\n| [[Cell]] | x |", f"<td>{link('cell', 'Cell')}</td>"),
        ("> [[Quoted]]", f"<p>{link('quoted', 'Quoted')}</p>"),
        ("<span>[[Inline Html]]</span>", f"<span>{link('inline-html', 'Inline Html')}</span>"),
    ],
    ids=["emphasis", "list", "table", "quote", "inline-html"],
)
def test_link_inside_other_markup(text, expected):
    assert expected in render(text)


# ---------------------------------------------------------------------------
# Tables: the ``|`` in ``[[Page|label]]`` is not a column break
# ---------------------------------------------------------------------------


def test_labelled_links_in_a_table_stay_in_their_cell():
    html = render(
        "| Page | What |\n"
        "|------|------|\n"
        "| [[Tracker|Product & Architecture]] | Vision, architecture |\n"
        "| [[Tracker_CI_CD|CI/CD]] | Docker, build pipeline |\n"
    )
    assert f"<td>{link('tracker', 'Product &amp; Architecture')}</td>" in html
    assert "<td>Vision, architecture</td>" in html
    assert f"<td>{link('tracker-ci-cd', 'CI/CD')}</td>" in html
    assert "<td>Docker, build pipeline</td>" in html
    assert "[[" not in html
    assert html.count("<td>") == 4


def test_labelled_link_in_a_table_header():
    html = render("| [[Page|Label]] | b |\n|---|---|\n| x | y |")
    assert f"<th>{link('page', 'Label')}</th>" in html
    assert html.count("<th>") == 2


def test_table_without_outer_pipes_keeps_labelled_link():
    html = render("a | b\n--|--\n[[Page|Label]] | x")
    assert f"<td>{link('page', 'Label')}</td>" in html
    assert "<td>x</td>" in html


@pytest.mark.parametrize(
    "row",
    ["| `[[a|b]]` | x |", "| \\| | x |", "| a | b |"],
    ids=["code-span", "escaped-pipe", "plain"],
)
def test_other_table_cells_split_as_before(row):
    assert render(f"| h1 | h2 |\n|---|---|\n{row}").count("<td>") == 2


def test_heading_link_keeps_its_anchor():
    html = render("# [[Heading Link]]")
    assert link("heading-link", "Heading Link") in html
    assert 'id="user-content-heading-link"' in html


def test_issue_key_in_a_label_is_not_linked_twice():
    html = render("[[Page|ACME-1 label]] and ACME-1")
    assert link("page", "ACME-1 label") in html
    assert html.count("/issue/ACME-1/") == 1


def test_without_a_project_the_link_has_an_empty_key():
    assert render("[[Home]]", project_key="") == f"<p>{link('home', 'Home', project_key='')}</p>"


def test_project_key_builds_the_url():
    assert link("home", "Home", project_key="OPS") in render("[[Home]]", project_key="OPS")


# ---------------------------------------------------------------------------
# Links into another project's wiki: [[KEY:Page]]
# ---------------------------------------------------------------------------


def render_keys(text: str, keys: dict[str, str] | None, project_key: str = "ACME") -> str:
    return str(render_wiki_markdown(text, project_key=project_key, wiki_link_keys=keys))


def test_a_known_key_links_into_that_projects_wiki():
    html = render_keys("See [[OPS:Run Book]] and [[ops:Run Book|the runbook]].", {"OPS": "OPS"})
    assert link("run-book", "OPS:Run Book", project_key="OPS") in html
    assert link("run-book", "the runbook", project_key="OPS") in html


def test_a_retired_key_links_under_the_key_it_maps_to():
    assert link("run-book", "OLD:Run Book", project_key="OPS") in render_keys("[[OLD:Run Book]]", {"OLD": "OPS"})


@pytest.mark.parametrize("keys", [{}, {"OPS": "OPS"}, None], ids=["no-keys", "other-keys", "unresolved"])
def test_a_word_that_names_no_project_stays_part_of_the_title(keys):
    html = render_keys("[[Q3: Plans]] and [[Note:Draft]]", keys)
    assert link("q3-plans", "Q3: Plans") in html
    assert link("notedraft", "Note:Draft") in html


def test_the_own_key_links_into_the_own_wiki_by_the_rest():
    assert link("run-book", "ACME:Run Book") in render_keys("[[ACME:Run Book]]", {"ACME": "ACME"})


def test_a_key_in_code_is_left_as_written():
    html = render_keys("`[[OPS:Run Book]]`", {"OPS": "OPS"})
    assert "/wiki/" not in html and "[[OPS:Run Book]]" in html


def test_a_key_left_out_of_the_mapping_is_a_title_like_an_unknown_one():
    """The caller leaves out a project the reader may not read: it renders as a key no project has."""
    keys = {"OPS": "OPS"}
    hidden = render_keys("[[SECRET:Roadmap]] wiki:SECRET/roadmap", keys)
    unknown = render_keys("[[QZXVQA:Roadmap]] wiki:QZXVQA/roadmap", keys)
    assert hidden.replace("SECRET", "K").replace("secret", "k") == (
        unknown.replace("QZXVQA", "K").replace("qzxvqa", "k")
    )
    assert link("secretroadmap", "SECRET:Roadmap") in hidden


# ---------------------------------------------------------------------------
# Bare wiki:KEY/slug mentions
# ---------------------------------------------------------------------------


def test_a_bare_mention_links_the_page():
    html = render_keys("Background: wiki:OPS/run-book.", {"OPS": "OPS"})
    assert link("run-book", "wiki:OPS/run-book", project_key="OPS") in html


def test_a_mention_of_a_key_no_project_has_stays_text():
    html = render_keys("wiki:NOPE/run-book", {"OPS": "OPS"})
    assert "<a" not in html and "wiki:NOPE/run-book" in html


@pytest.mark.parametrize(
    "text",
    ["`wiki:OPS/run-book`", "[wiki:OPS/run-book](https://example.org/)", "https://example.org/wiki:OPS/run-book"],
    ids=["code", "link-text", "url"],
)
def test_a_mention_in_code_link_text_or_a_url_is_not_linked_again(text):
    assert "/projects/OPS/wiki/" not in render_keys(text, {"OPS": "OPS"})


def test_a_mention_with_an_underscore_is_linked_whole():
    html = render_keys("wiki:OPS/run_book", {"OPS": "OPS"})
    assert link("run-book", "wiki:OPS/run_book", project_key="OPS") in html


def test_a_key_with_a_rest_that_makes_no_slug_is_a_title():
    assert link("ops", "OPS: !!!") in render_keys("[[OPS: !!!]]", {"OPS": "OPS"})
