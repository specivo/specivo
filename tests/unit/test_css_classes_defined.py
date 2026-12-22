"""Every CSS class the templates and the frontend scripts put on an element is defined somewhere.

A class that no stylesheet defines fails silently: the element just loses its look. Pages once used
Bootstrap form names (``form-control``), utility classes Specivo does not ship (``mb-2``, ``d-flex``)
and button variants nobody wrote (``sp-btn-danger-subtle``), and nothing noticed.

A class counts as defined when:

- a selector in the bundled Specivo stylesheet (``frontend/css/specivo.css`` and its imports) or in
  a vendor stylesheet every page loads (Font Awesome, EasyMDE) names it. Bootstrap is loaded too,
  for its dropdown script, but its class names do not count: Specivo pages use their own.
- it is a hook: a script selects it (a hyphenated ``.name`` in ``frontend/js``, ``classList.contains``)
  or a test finds it as a class (``.name`` selector, ``class="..."`` it matches, ``"name" in html``).
  Hooks are how scripts and tests find elements, so they need no style.
- it is in ``ALLOWED`` below, with the reason.

What is checked: static ``class="..."`` attributes of every template under ``specivo/templates``;
the string literals of Alpine ``:class`` bindings that end up as classes (object keys, ternary
branches); and class strings the scripts set (``classList.add/toggle/replace/remove``,
``className =``, ``class="..."`` inside markup strings). Inside a class attribute, the branches of a
``{{ 'a' if x else 'b' }}`` expression are checked too; other template code is not evaluated. A name
built from template code or a ``${}`` placeholder (``sp-cal-kind-{{ kind }}``) is checked by its
literal start: some defined class must go on from it.

Not checked (known gaps, kept for simplicity): classes passed to macros as arguments or held in
``{% set %}`` variables, Jinja expressions other than a plain ``'a' if x else 'b'`` (``x and 'a'``,
``'x-%s' % k``), Alpine array syntax, and markup that Python code builds.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from functools import cache
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
CSS_ENTRY = ROOT / "frontend/css/specivo.css"
VENDOR_CSS = (
    ROOT / "specivo/static/vendor/font-awesome/4.7.0/css/font-awesome.min.css",
    ROOT / "specivo/static/vendor/easymde.2.18.0.min.css",
)
TEMPLATES = ROOT / "specivo/templates"
JS = ROOT / "frontend/js"
TESTS = ROOT / "tests"

# Classes that are defined, but not in a stylesheet this test reads. Keep it short; every entry
# says where its style comes from. An entry nothing uses any more fails the last test below.
ALLOWED: dict[str, str] = {
    "htmx-indicator": "htmx injects the indicator style itself (htmx.config.includeIndicatorStyles)",
}

# Stands in for template code or a ${} placeholder inside a class name.
_MARK = "\x00"
_CONTINUATIONS = frozenset("-_0123456789")

_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_CSS_IMPORT = re.compile(r"""@import\s+["']([^"']+)["']""")
_CSS_SELECTOR = re.compile(r"([^{}]+)\{")
_CSS_CLASS = re.compile(r"\.([A-Za-z_][\w-]*)")

# A plain class attribute; Alpine's :class and x-bind:class are read separately.
_CLASS_ATTR = re.compile(r"""(?<![:\w-])class=(["'])(.*?)\1""", re.DOTALL)
_BIND_ATTR = re.compile(r"""(?<![\w-])(?::|x-bind:)class=(["'])(.*?)\1""", re.DOTALL)
_JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.DOTALL)
_JINJA_CODE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.DOTALL)
_JINJA_EXPRESSION = re.compile(r"\{\{-?(.*?)-?\}\}", re.DOTALL)

_STRING = re.compile(r"""(['"`])((?:\\.|(?!\1).)*)\1""", re.DOTALL)
_BARE_KEY = re.compile(r"[{,]\s*([A-Za-z_][\w-]*)\s*:")
_JS_PLACEHOLDER = re.compile(r"\$\{[^}]*\}")
# toggle() takes one class (its second argument is the switch); add, remove and replace take classes.
_JS_CLASS_LIST = re.compile(r"classList\.(?:add|replace|remove)\(([^)]*)\)")
_JS_CLASS_TOGGLE = re.compile(r"""classList\.toggle\(\s*((['"`]).*?\2)""")
_JS_CLASS_NAME = re.compile(r"className\s*\+?=(?!=)\s*([^;\n]+)")
_JS_MARKUP_CLASS = re.compile(r"""class=\\?["']([^"'\\]*)""")
# JavaScript identifiers cannot hold a hyphen, so a hyphenated ".name" in a script is a selector.
_JS_SELECTOR = re.compile(r"\.([A-Za-z_]\w*(?:-[\w]+)+)")
_JS_CONTAINS = re.compile(r"""classList\.contains\(\s*['"]([\w-]+)['"]""")
# A test finds an element by class: a ".name" selector (".sp-x", "form.sp-x"), a class="..."
# attribute it matches, or a bare '"sp-x" in html' / 'not in' check. Ids and other attributes that
# share a class's name do not count.
_TEST_SELECTOR = re.compile(r"\.([A-Za-z_]\w*(?:-\w+)+)(?![\w-])")
_TEST_CLASS_ATTR = re.compile(r"""class=\\?["']([^"'\\{]*)""")
_TEST_NAME_IN = re.compile(r"""["']([A-Za-z_]\w*(?:-\w+)+)["']\s+(?:not\s+)?in\b""")


def _bundled_files(entry: Path, seen: set[Path] | None = None) -> set[Path]:
    """The stylesheet *entry* and every file its ``@import`` chain reaches."""
    seen = set() if seen is None else seen
    if entry in seen:
        return seen
    seen.add(entry)
    for target in _CSS_IMPORT.findall(_CSS_COMMENT.sub("", entry.read_text())):
        _bundled_files((entry.parent / target).resolve(), seen)
    return seen


def _selector_classes(css: str) -> set[str]:
    """Class names in the selectors of *css* (comments and declarations left out)."""
    found: set[str] = set()
    for selector in _CSS_SELECTOR.findall(_CSS_COMMENT.sub("", css)):
        found.update(_CSS_CLASS.findall(selector))
    return found


@cache
def _styled() -> frozenset[str]:
    found: set[str] = set()
    for path in [*_bundled_files(CSS_ENTRY.resolve()), *VENDOR_CSS]:
        found |= _selector_classes(path.read_text())
    return frozenset(found)


def _sources(root: Path, pattern: str) -> Iterator[tuple[Path, str]]:
    for path in sorted(root.rglob(pattern)):
        if "node_modules" not in path.parts:
            yield path, path.read_text(errors="replace")


@cache
def _hooks() -> frozenset[str]:
    """Hyphenated names that a script selects or a test refers to."""
    found: set[str] = set()
    for _, text in _sources(JS, "*.js"):
        found.update(_JS_SELECTOR.findall(text))
        found.update(_JS_CONTAINS.findall(text))
    this_file = Path(__file__).resolve()
    for path, text in _sources(TESTS, "*.py"):
        if path.resolve() != this_file:
            found.update(_TEST_SELECTOR.findall(text))
            found.update(_TEST_NAME_IN.findall(text))
            for value in _TEST_CLASS_ATTR.findall(text):
                found.update(value.split())
    return frozenset(found)


@cache
def _known() -> frozenset[str]:
    return _styled() | _hooks() | frozenset(ALLOWED)


def _is_defined(token: str) -> bool:
    known = _known()
    if _MARK not in token:
        return token in known
    start, _, rest = token.partition(_MARK)
    if not start:
        return _is_defined_tail(rest, known)
    # "name{% if %}…": a whole class followed by template code.
    if start in known:
        return True
    # "sp-cal-kind-{{ kind }}" or "e{{ status_code }}": some known name goes on from the start;
    # a start without a separator must go on with one or with a digit ("e404", not "error").
    stem = start if start.endswith(("-", "_")) else None
    return any(
        name.startswith(start) and (stem or name[len(start) : len(start) + 1] in _CONTINUATIONS) for name in known
    )


def _is_defined_tail(rest: str, known: frozenset[str]) -> bool:
    """A token that starts with template code: ``{% if x %}active{% endif %}`` or ``{{ x }}-on``."""
    piece = next((part for part in rest.split(_MARK) if part), "")
    if not piece.startswith(("-", "_")):
        # A whole class written right after the code must exist as it is.
        return not piece or piece in known
    return any(piece in name for name in known)


def _tokens(value: str) -> list[str]:
    """Class tokens of an attribute value or class string; template code becomes ``_MARK``."""
    return [token for token in value.split() if token.strip(_MARK)]


def _template_class_values(text: str) -> Iterator[str]:
    for _, value in _CLASS_ATTR.findall(text):
        yield _JINJA_CODE.sub(_MARK, value)
        for expression in _JINJA_EXPRESSION.findall(value):
            yield from _jinja_literals(expression)


def _jinja_literals(expression: str) -> Iterator[str]:
    """The branches of ``{{ 'a' if x else 'b' }}``; a literal followed by ``~`` starts a built name."""
    for match in _STRING.finditer(expression):
        before = expression[: match.start()].rstrip()
        after = expression[match.end() :].lstrip()
        if not (before == "" or before.endswith(" else")):
            continue
        if after.startswith("~"):
            yield match.group(2) + _MARK
        elif after == "" or after.startswith(("if ", "|")):
            yield match.group(2)


def _binding_literals(expression: str) -> Iterator[str]:
    """The literals of an Alpine ``:class`` expression that become classes.

    An object key (``{ 'open': x }``), a ternary branch (``x ? 'on' : 'off'``) or the whole
    expression; a literal followed by ``+`` is the start of a built name. Literals compared with
    ``===`` are values, not classes, and are skipped.
    """
    for match in _STRING.finditer(expression):
        before = expression[: match.start()].rstrip()[-1:]
        after = expression[match.end() :].lstrip()
        if after.startswith("+"):
            yield match.group(2) + _MARK
        elif _is_class_literal(before, after):
            yield match.group(2)
    yield from _BARE_KEY.findall(_STRING.sub("''", expression))


def _is_class_literal(before: str, after: str) -> bool:
    """Whether a literal between *before* (one character) and *after* is a class, not a value."""
    if after.startswith(("=", "!", "<", ">")):
        return False
    if before in ("{", ","):
        return after.startswith(":")
    return before in ("", "?", ":")


def _template_binding_values(text: str) -> Iterator[str]:
    for _, expression in _BIND_ATTR.findall(text):
        yield from _binding_literals(_JINJA_CODE.sub(_MARK, expression))


def _js_class_values(text: str) -> Iterator[str]:
    for pattern in (_JS_CLASS_LIST, _JS_CLASS_TOGGLE, _JS_CLASS_NAME):
        for match in pattern.finditer(text):
            for _, literal in _STRING.findall(match.group(1)):
                yield _JS_PLACEHOLDER.sub(_MARK, literal)
    for value in _JS_MARKUP_CLASS.findall(text):
        yield _JS_PLACEHOLDER.sub(_MARK, value)


def _undefined(values: Iterable[str]) -> list[str]:
    return sorted(
        {token.replace(_MARK, "{…}") for value in values for token in _tokens(value) if not _is_defined(token)}
    )


def _report(found: dict[str, list[str]]) -> str:
    lines = [f"  {name}: {', '.join(missing)}" for name, missing in sorted(found.items())]
    return "classes no stylesheet defines (fix them, or see ALLOWED):\n" + "\n".join(lines)


def _templates() -> Iterator[tuple[str, str]]:
    for path, text in _sources(TEMPLATES, "*.html"):
        yield str(path.relative_to(ROOT)), _JINJA_COMMENT.sub("", text)


def test_template_class_attributes_use_defined_classes() -> None:
    found = {name: missing for name, text in _templates() if (missing := _undefined(_template_class_values(text)))}
    assert not found, _report(found)


def test_alpine_class_bindings_use_defined_classes() -> None:
    found = {name: missing for name, text in _templates() if (missing := _undefined(_template_binding_values(text)))}
    assert not found, _report(found)


def test_scripts_set_only_defined_classes() -> None:
    found = {
        str(path.relative_to(ROOT)): missing
        for path, text in _sources(JS, "*.js")
        if (missing := _undefined(_js_class_values(text)))
    }
    assert not found, _report(found)


def test_bootstrap_class_names_do_not_count_as_defined() -> None:
    # Bootstrap's form and dropdown names rendered without Specivo's look; they must be flagged.
    for name in ("form-control", "form-control-sm", "dropdown-menu-end", "d-flex", "mb-2"):
        assert not _is_defined(name), name


def test_a_built_name_is_checked_by_its_literal_start() -> None:
    assert _is_defined(f"sp-btn-{_MARK}")
    assert _is_defined(f"e{_MARK}")  # e404, e403 and e500 are styled
    assert not _is_defined(f"sp-no-such-prefix-{_MARK}")
    assert not _is_defined(f"sp-b{_MARK}")  # "sp-btn" goes on with a letter, not a separator
    assert _is_defined(f"{_MARK}sp-btn{_MARK}")
    assert not _is_defined(f"{_MARK}sp-no-such-class{_MARK}")
    assert not _is_defined(f"{_MARK}btn{_MARK}")  # only part of "sp-btn"
    assert _is_defined(f"{_MARK}-primary")


def test_alpine_bindings_yield_keys_and_branches_not_compared_values() -> None:
    literals = list(_binding_literals("{ 'open': isOpen, active: tab === 'general' }"))
    assert sorted(literals) == ["active", "open"]
    literals = list(_binding_literals("kind === 'success' ? 'flash-success' : 'flash-error'"))
    assert literals == ["flash-success", "flash-error"]
    assert list(_binding_literals("'icon-' + preset.icon")) == [f"icon-{_MARK}"]


def test_jinja_expressions_yield_their_branches_not_compared_values() -> None:
    assert list(_jinja_literals(" ' sp-a' if kind == 'form-input' else '' ")) == [" sp-a", ""]
    assert list(_jinja_literals(" 'sp-cal-kind-' ~ kind ")) == [f"sp-cal-kind-{_MARK}"]


def test_script_class_strings_skip_switches_and_comparisons() -> None:
    script = "el.classList.toggle('sp-on', state === 'open'); if (el.className === 'x') {}"
    assert list(_js_class_values(script)) == ["sp-on"]


def test_every_allowed_class_is_still_used_and_still_unstyled() -> None:
    used: set[str] = set()
    for _, text in _templates():
        for value in [*_template_class_values(text), *_template_binding_values(text)]:
            used.update(_tokens(value))
    for _, text in _sources(JS, "*.js"):
        for value in _js_class_values(text):
            used.update(_tokens(value))
    stale = sorted(name for name in ALLOWED if name not in used or name in _styled() | _hooks())
    assert not stale, f"drop these ALLOWED entries, nothing needs them: {stale}"
