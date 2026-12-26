"""Classes and anchors at the shared Markdown rendering boundary."""

import pytest

from specivo.services.markdown_service import render_plain_markdown, render_wiki_markdown

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("render", [render_plain_markdown, render_wiki_markdown])
def test_raw_layout_classes_are_removed(render):
    html = render(
        '<div class="position-fixed top-0 w-100 h-100 toc"><span class="w-100 k">Body</span></div>\n\n'
        '<pre class="top-0"><code class="w-100 language-python">sample</code></pre>'
    )

    assert '<div class="toc"><span class="k">Body</span></div>' in html
    assert '<pre><code class="language-python">sample</code></pre>' in html


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            '```python hl_lines="1"\nprint(42)\n```',
            ('class="codehilite"', 'class="hll"', 'class="nb"', 'class="p"', 'class="mi"'),
        ),
        (
            '``` { .python linenums=true linenospecial=2 filename="example.py" }\na = 1\nb = 2\n```',
            (
                '<table class="codehilitetable">',
                'class="filename"',
                '<td class="linenos">',
                '<td class="code">',
                'class="linenodiv"',
                'class="normal"',
                'class="special"',
            ),
        ),
        ("``` { .c++ use_pygments=false }\nint x;\n```", ('<code class="language-c++">',)),
        ("[TOC]\n\n## Overview", ('<div class="toc">',)),
    ],
)
def test_renderer_classes_survive(source, expected):
    html = render_wiki_markdown(source)

    for markup in expected:
        assert markup in html


def test_heading_and_raw_anchor_links_resolve_with_prefixed_ids():
    html = render_wiki_markdown(
        "[TOC]\n\n## Overview\n\n## Overview\n\n"
        "[Go](#overview) and [external](/other/#overview).\n\n"
        '<h3 id="user-content-overview">Custom heading</h3>\n\n'
        '<a title="Heading link" href="#user-content-overview">Custom heading link</a>\n\n'
        '<a id="café"></a>\n\n[Jump](#caf%C3%A9) and [Page activity](#issue-activity) and [Top](#).'
    )

    assert '<h2 id="user-content-overview">Overview</h2>' in html
    assert '<h2 id="user-content-overview_1">Overview</h2>' in html
    assert html.count('href="#user-content-overview"') == 2
    assert 'href="#user-content-overview_1"' in html
    assert '<h3 id="user-content-user-content-overview">' in html
    assert 'href="#user-content-user-content-overview"' in html
    assert 'id="user-content-café"' in html
    assert 'href="#user-content-caf%C3%A9"' in html
    assert 'href="/other/#overview"' in html
    assert 'href="#issue-activity"' in html
    assert 'href="#"' in html
