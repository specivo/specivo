"""Unit tests for ``markdown_service.extract_links``: the links the renderer makes of a text.

The entity link graph is built from these, so they must be exactly the links a
reader sees: ``[[Page]]`` wiki links, ``KEY-123`` issue references, links to
issues, wiki pages and attachments of this instance, and bare attachment
filenames; never anything in code, raw HTML or (for issue keys) link text.
"""

from __future__ import annotations

import pytest

from specivo.services.markdown_service import FoundLink, classify_link_target, extract_links

pytestmark = pytest.mark.unit

ORIGIN = "https://tracker.example.com"


def _kinds(text: str) -> list[tuple[str, str]]:
    return [(link.kind, link.target) for link in extract_links(text, ORIGIN)]


class TestWikiLinks:
    def test_simple_link(self):
        assert extract_links("See [[Page_Name]]") == [FoundLink("wiki", "page-name")]

    def test_link_with_display_text(self):
        assert extract_links("[[Page|Show This]]") == [FoundLink("wiki", "page", label="Show This")]

    def test_multiple_links_in_order_duplicates_kept(self):
        """The extractor reports every link; the service de-duplicates."""
        assert _kinds("[[A]] and [[B]] then [[A]]") == [("wiki", "a"), ("wiki", "b"), ("wiki", "a")]

    def test_slug_normalisation(self):
        assert _kinds("[[My Page]] [[My_Other_Page]]") == [("wiki", "my-page"), ("wiki", "my-other-page")]

    def test_empty_link_is_not_a_link(self):
        assert extract_links("[[]]") == []

    def test_link_in_multiline(self):
        text = "# Heading\n\nSee [[Page_One]] for details.\n\nAlso read [[Page_Two|the other page]]."
        assert extract_links(text) == [
            FoundLink("wiki", "page-one"),
            FoundLink("wiki", "page-two", label="the other page"),
        ]

    def test_label_reads_as_written(self):
        assert extract_links("[[Page|a <b> \\_c]]") == [FoundLink("wiki", "page", label="a <b> \\_c")]

    def test_labelled_links_in_a_table_are_found(self):
        """The label's ``|`` is part of the link, not a column break."""
        text = "| Page | What |\n|---|---|\n| [[Page_One|One]] | first |\n| [[Page Two|Two]] | second |\n"
        assert extract_links(text) == [
            FoundLink("wiki", "page-one", label="One"),
            FoundLink("wiki", "page-two", label="Two"),
        ]

    def test_no_links(self):
        assert extract_links("plain text") == []
        assert extract_links("") == []
        assert extract_links(None) == []


class TestIssueReferences:
    def test_issue_key(self):
        assert _kinds("Fixed in ACME-12, see also OPS-3.") == [("issue", "ACME-12"), ("issue", "OPS-3")]

    def test_key_in_link_text_is_the_link_not_a_second_reference(self):
        """``[ACME-5](/issue/ACME-5/)`` is one link, whose label is the key itself."""
        assert extract_links("[ACME-5](/issue/ACME-5/)") == [FoundLink("issue", "ACME-5")]

    def test_key_after_a_slash_is_part_of_a_path(self):
        assert _kinds("path/ACME-1 here") == []


class TestNotLinks:
    def test_code_and_raw_html_are_not_links(self):
        """Only the links the page renders count; code and raw HTML show theirs as written."""
        text = (
            "See [[Real Page]] and ACME-1.\n\n"
            "```\n[[Fenced]] ACME-2\n```\n\n"
            "    [[Indented]] ACME-3\n\n"
            "Inline `[[Inline]] ACME-4` code.\n\n"
            "<div>\n[[Raw Html]] ACME-5\n</div>\n"
        )
        assert _kinds(text) == [("wiki", "real-page"), ("issue", "ACME-1")]

    def test_text_over_the_render_budget_is_scanned_as_written(self):
        """The page shows such text as plain text; its links still make the graph, code and all."""
        text = "`[[In Code]] ACME-9` " + "[" * 30000 + " [[After]]"
        assert _kinds(text) == [("wiki", "in-code"), ("wiki", "after"), ("issue", "ACME-9")]


class TestInstanceLinks:
    def test_relative_issue_and_wiki_links(self):
        text = "[a](/issue/OPS-3/) [b](/projects/OPS/issues/OPS-4/) [c](/projects/ops/wiki/run-book/history/)"
        assert extract_links(text, ORIGIN) == [
            FoundLink("issue", "OPS-3", label="a"),
            FoundLink("issue", "OPS-4", label="b"),
            FoundLink("wiki", "run-book", label="c", project_key="OPS"),
        ]

    def test_absolute_links_on_this_instance_only(self):
        text = (
            "[here](https://tracker.example.com/issue/OPS-3/) "
            "[elsewhere](https://other.example.org/issue/OPS-4/) "
            "<https://TRACKER.example.com/projects/OPS/wiki/faq/>"
        )
        assert extract_links(text, ORIGIN) == [
            FoundLink("issue", "OPS-3", label="here"),
            FoundLink("wiki", "faq", project_key="OPS"),
        ]

    def test_absolute_links_need_a_known_origin(self):
        assert extract_links("[x](https://tracker.example.com/issue/OPS-3/)") == []

    def test_attachment_url(self):
        assert _kinds("[file](/api/v1/attachments/7/download/) [f](/attachments/9/download/)") == [("attachment", "9")]

    def test_wiki_route_segments_are_not_pages(self):
        assert _kinds("[t](/projects/OPS/wiki/trash/) [n](/projects/OPS/wiki/new/)") == []

    def test_bare_filenames_are_attachments(self):
        assert extract_links("[the spec](my%20spec.pdf) ![chart](chart.png)") == [
            FoundLink("file", "my spec.pdf", label="the spec"),
            FoundLink("file", "chart.png", label="chart"),
        ]

    def test_other_targets_are_ignored(self):
        assert _kinds("[a](mailto:x@example.com) [b](#section) [c](https://example.org/) [d](/projects/)") == []


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("/issue/ACME-1/", FoundLink("issue", "ACME-1")),
        ("/issue/ACME-1", FoundLink("issue", "ACME-1")),
        ("/issue/ACME-1/edit/", FoundLink("issue", "ACME-1")),
        ("/issue/acme-1/", None),
        ("/projects/ACME/wiki/Some-Page/", FoundLink("wiki", "some-page", project_key="ACME")),
        ("https://tracker.example.com:443/issue/ACME-1/", None),
        ("http://tracker.example.com/issue/ACME-1/", None),
        ("report.csv", FoundLink("file", "report.csv")),
        ("dir/report.csv", None),
    ],
)
def test_classify_link_target(target: str, expected: FoundLink | None):
    assert classify_link_target(target, ORIGIN) == expected


class TestCrossProjectWikiLinks:
    """``[[KEY:Page]]`` carries both readings; which one is stored is decided by whether ``KEY`` names a project."""

    def test_a_key_prefix_is_kept_beside_the_whole_title(self):
        assert extract_links("See [[OTHER:Some Page]]") == [
            FoundLink("wiki", "othersome-page", prefixed=("OTHER", "some-page"))
        ]

    def test_the_key_is_read_in_any_case_and_a_label_is_kept(self):
        assert extract_links("[[other: Some Page|the design]]") == [
            FoundLink("wiki", "other-some-page", label="the design", prefixed=("OTHER", "some-page"))
        ]

    @pytest.mark.parametrize(
        ("text", "slug"),
        [
            ("[[Plain Page]]", "plain-page"),
            ("[[: Leading colon]]", "leading-colon"),
            ("[[Trailing colon:]]", "trailing-colon"),
            ("[[Two words: rest]]", "two-words-rest"),
            ("[[3D: Models]]", "3d-models"),
        ],
    )
    def test_text_without_a_key_shaped_prefix_has_no_second_reading(self, text, slug):
        assert extract_links(text) == [FoundLink("wiki", slug)]

    def test_only_the_first_colon_splits(self):
        assert extract_links("[[OTHER:Q3: Plans]]") == [
            FoundLink("wiki", "otherq3-plans", prefixed=("OTHER", "q3-plans"))
        ]

    def test_in_code_it_is_no_link(self):
        assert extract_links("`[[OTHER:Some Page]]`\n\n```\n[[OTHER:Page]]\n```") == []

    def test_text_over_the_render_budget_is_scanned_with_both_readings(self, monkeypatch):
        monkeypatch.setattr("specivo.services.markdown_service.render_hazard", lambda *_: "size")
        assert extract_links("[[OTHER:Page]] wiki:OPS/run-book") == [
            FoundLink("wiki", "otherpage", prefixed=("OTHER", "page")),
            FoundLink("wiki", "run-book", project_key="OPS"),
        ]


class TestWikiMentions:
    """A bare ``wiki:KEY/slug`` in text is a mention of that page, read with the ref grammar."""

    def test_a_bare_ref_is_a_mention(self):
        assert extract_links("Background: wiki:ops/Run-Book.") == [FoundLink("wiki", "run-book", project_key="OPS")]

    @pytest.mark.parametrize(
        "text",
        [
            "`wiki:OPS/run-book`",
            "```\nwiki:OPS/run-book\n```",
            "<div>\nwiki:OPS/run-book\n</div>",
            "see/wiki:OPS/run-book",
            "mywiki:OPS/run-book",
            "wiki:OPS",
            "wiki:/run-book",
        ],
        ids=["code-span", "fence", "raw-html", "path", "inside-word", "no-slug", "no-key"],
    )
    def test_code_paths_and_partial_refs_are_no_mention(self, text):
        assert extract_links(text) == []

    def test_a_url_holding_one_is_only_the_url(self):
        assert extract_links("https://example.org/wiki:OPS/run-book", ORIGIN) == []

    def test_link_text_is_no_mention(self):
        assert extract_links(f"[wiki:OPS/run-book]({ORIGIN}/issue/OPS-1/)", ORIGIN) == [
            FoundLink("issue", "OPS-1", label="wiki:OPS/run-book")
        ]


class TestRenderAndStoreAgree:
    """The page a ``[[...]]`` link renders to is the page its stored row names."""

    KEYS = {"ACME": "ACME", "OPS": "OPS", "OLD": "OPS"}
    IDS = {"ACME": 1, "OPS": 2, "OLD": 2}

    @pytest.mark.parametrize(
        "written",
        [
            "Plain Page",
            "OPS:Run Book",
            "ops: Run Book",
            "OLD:Run Book",
            "ACME:Run Book",
            "NOPE:Run Book",
            "Q3: Plans",
            "OPS: !!!",
            "OPS:Q3: Plans",
        ],
    )
    def test_the_rendered_target_is_the_stored_one(self, written):
        """A reader of every wiki sees the row without ``prefix_project_id``; that row names the rendered page."""
        from specivo.services.entity_link_store import wiki_link_rows
        from specivo.services.markdown_wiki_links import wiki_link_target

        rendered = wiki_link_target(written, "ACME", self.KEYS)
        (found,) = extract_links(f"[[{written}]]")
        rows = [r for r in wiki_link_rows(found, self.IDS["ACME"], self.IDS) if r.prefix_project_id is None]
        assert len(rows) == 1
        by_id = {1: "ACME", 2: "OPS"}
        assert (by_id[rows[0].target_project_id], rows[0].target_ref) == rendered

    @pytest.mark.parametrize("written", ["OPS:Run Book", "OLD:Run Book", "NOPE:Run Book", "Q3: Plans"])
    def test_a_reader_of_no_other_wiki_gets_the_own_title(self, written):
        """Without the key's wiki the page renders the own-wiki title; the row for that reader names it."""
        from specivo.services.entity_link_store import wiki_link_rows
        from specivo.services.markdown_wiki_links import wiki_link_target

        rendered = wiki_link_target(written, "ACME", {"ACME": "ACME"})
        (found,) = extract_links(f"[[{written}]]")
        rows = [r for r in wiki_link_rows(found, self.IDS["ACME"], self.IDS) if r.target_project_id == 1]
        assert [(r.target_ref, r.only_if_resolved) for r in rows] == [(rendered[1], True)]

    def test_a_rest_that_makes_no_slug_is_no_prefix(self):
        assert extract_links("[[OPS: !!!]]") == [FoundLink("wiki", "ops")]

    def test_a_mention_slug_runs_through_underscores(self):
        assert extract_links("wiki:OPS/run_book next") == [FoundLink("wiki", "run-book", project_key="OPS")]
