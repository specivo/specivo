"""The word list of the synthetic text: plain, neutral English, ordered from the most to the least frequent.

The generator draws word ranks log-uniformly (a Zipf-like law), so the words
near the top appear in a large share of the rows and the ones at the bottom in
very few. The first entries are stop words, which the English full-text
configuration drops, as in real text. The runner's search terms are picked by
rank from this list (``COMMON``, ``MEDIUM``), and :data:`ABSENT` is a word the
list does not hold, for a search that matches nothing.
"""

from __future__ import annotations

_STOP = "the of and to in a is for on with that this it as be at by from or an are was will not can".split()  # noqa: SIM905 - a word list reads better as text

_DOMAIN = """
server error request page user report update issue build release test data file service team project
version change review design setup config message field value list task note query index cache
timeout network storage memory backup restore import export login account access role group member
plan sprint board label filter search result chart table column row form button link menu window
screen layout style theme color font image upload download document draft section heading summary
detail comment reply thread status priority owner deadline schedule meeting calendar event reminder
invoice order customer product price payment shipping delivery address region country language
format number date time zone record entry log trace metric alert rule policy check limit quota
retry queue worker job batch stream topic channel webhook token key secret session cookie header
module plugin package library framework runtime driver adapter client gateway proxy balancer router
cluster node replica shard partition volume disk snapshot image container registry pipeline stage
branch commit merge conflict patch diff tag milestone roadmap backlog epic story subtask bug feature
support question answer guide manual tutorial example sample template preset default option toggle
switch slider input output signal sensor device printer scanner camera speaker monitor keyboard mouse
garden river mountain forest valley harbor bridge tower station market library museum theater stadium
kitchen bakery orchard meadow lantern compass anchor beacon canvas pencil marble copper silver amber
coral maple cedar willow birch aspen falcon heron otter badger beaver salmon walnut almond pepper ginger
""".split()  # noqa: SIM905 - a word list reads better as text

#: A long tail of rare made-up words, so the vocabulary has a few thousand entries.
_SYLLABLES = ("ka", "lo", "mi", "ne", "su", "ta", "ri", "po", "ve", "zu", "ba", "de", "fi", "go", "hu")


def _tail(count: int) -> list[str]:
    words: list[str] = []
    n = len(_SYLLABLES)
    for i in range(count):
        a, b, c = i % n, (i // n) % n, (i // (n * n)) % n
        words.append(f"{_SYLLABLES[a]}{_SYLLABLES[b]}{_SYLLABLES[c]}x")
    return words


WORDS: tuple[str, ...] = tuple(dict.fromkeys([*_STOP, *_DOMAIN, *_tail(2_600)]))

#: Two frequent content words (each in roughly a tenth to a fifth of the issue texts).
COMMON: tuple[str, str] = ("server", "error")
#: A word of middling frequency (well under 1% of the rows).
MEDIUM = "lantern"
#: A word that appears nowhere in the generated text.
ABSENT = "quixotically"

if ABSENT in WORDS:
    raise RuntimeError(f"{ABSENT!r} must not be in the vocabulary: the search for it must match nothing")
