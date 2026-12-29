/* The pure rules of the transcript selection (transcript-select.js): no DOM writes, no requests.

   A selection is a list of ranges in one meeting. A range runs from the passage it was started on
   (`anchor`) to the one it was extended to (`head`), in either direction, with optional word offsets
   at its ends: `start` in the earlier passage, `end` in the later one, both in code points of the
   passage's stored text (what the excerpts API counts), never in UTF-16 units or rendered HTML.

   - partOf / partsOf: the ranges as the excerpts API's parts ({from, to, start_offset, end_offset}),
     in reading order, offsets dropped where they mean "the whole passage".
   - coveredNumbers: the passage numbers a selection takes in, in reading order.
   - codePointsBefore: a UTF-16 index in a text as a code point offset.
   - selectionKeyFor: which selection shortcut a key press means (L, I, D, A, Shift+Up, Shift+Down).
   - subjectFrom, partsLabel: a subject prefilled from the selected words, "12–15, 31".

   window.spTranscriptSelect exposes them for the E2E tests (tests/e2e/test_passage_links.py). */

/**
 * @typedef {{anchor: number, head: number, start: number|null, end: number|null}} SelRange
 *   anchor and head are passage numbers; start and end code point offsets (null: the whole passage end).
 * @typedef {{from: number, to?: number, start_offset?: number, end_offset?: number}} Part
 */

/** The most ranges one selection may hold (the excerpts API's limit of parts). */
export const MAX_RANGES = 50;

/**
 * The code point offset of UTF-16 index *index* in *text*.
 * @param {string} text
 * @param {number} index
 * @returns {number}
 */
export function codePointsBefore(text, index) {
    return Array.from(String(text).slice(0, Math.max(index, 0))).length;
}

/**
 * The length of *text* in code points.
 * @param {string} text
 * @returns {number}
 */
export function codeLength(text) {
    return Array.from(String(text)).length;
}

/**
 * *range* as one part of the excerpts API, given each passage's reading position and text length.
 * One passage: both offsets or neither (all of it). A range of passages: an offset at its own passage's
 * start or end is left out.
 * @param {SelRange} range
 * @param {Map<number, number>} order passage number -> reading position
 * @param {Map<number, number>} lengths passage number -> length in code points
 * @returns {Part|null} null when a passage of it is not on the page
 */
export function partOf(range, order, lengths) {
    if (!order.has(range.anchor) || !order.has(range.head)) return null;
    const forward = order.get(range.anchor) <= order.get(range.head);
    const first = forward ? range.anchor : range.head;
    const last = forward ? range.head : range.anchor;
    const start = offsetOf(range.start);
    const end = offsetOf(range.end);
    return first === last
        ? spanPart(first, start, end, lengths.get(first) || 0)
        : rangePart(first, last, start, end, lengths.get(last) || 0);
}

function offsetOf(value) {
    return value === null || value === undefined ? null : value;
}

/** One passage: both offsets, or neither for all of it. */
function spanPart(number, start, end, length) {
    const part = { from: number };
    const from = start === null ? 0 : start;
    const to = end === null ? length : end;
    if (to > from && (from > 0 || to < length)) {
        part.start_offset = from;
        part.end_offset = to;
    }
    return part;
}

/** A range of passages: an offset at its own passage's start or end is left out. */
function rangePart(first, last, start, end, lastLength) {
    const part = { from: first, to: last };
    if (start !== null && start > 0) part.start_offset = start;
    if (end !== null && end < lastLength) part.end_offset = end;
    return part;
}

/**
 * The parts of *ranges* in reading order (the server merges overlapping and touching ones).
 * @param {SelRange[]} ranges
 * @param {Map<number, number>} order
 * @param {Map<number, number>} lengths
 * @returns {Part[]}
 */
export function partsOf(ranges, order, lengths) {
    return ranges
        .map((range) => partOf(range, order, lengths))
        .filter((part) => part !== null)
        .sort((a, b) => order.get(a.from) - order.get(b.from)
            || (a.start_offset || 0) - (b.start_offset || 0));
}

/**
 * The passage numbers *ranges* take in, in reading order, each once.
 * @param {SelRange[]} ranges
 * @param {number[]} numbers every passage on the page, in reading order
 * @returns {number[]}
 */
export function coveredNumbers(ranges, numbers) {
    const index = new Map(numbers.map((n, i) => [n, i]));
    const taken = new Set();
    ranges.forEach((range) => {
        if (!index.has(range.anchor) || !index.has(range.head)) return;
        const a = index.get(range.anchor);
        const b = index.get(range.head);
        for (let i = Math.min(a, b); i <= Math.max(a, b); i += 1) taken.add(i);
    });
    return Array.from(taken).sort((x, y) => x - y).map((i) => numbers[i]);
}

/**
 * Parts as people read them: "12", "12–15", "12 (words)", joined with ", ".
 * @param {Part[]} parts
 * @returns {string}
 */
export function partsLabel(parts) {
    return parts.map((p) => {
        const span = p.to !== undefined && p.to !== p.from ? `${p.from}–${p.to}` : String(p.from);
        return span;
    }).join(', ');
}

/**
 * A subject prefilled from the selected words: the first sentence, at most *limit* characters,
 * cut at a word.
 * @param {string} text
 * @param {number} [limit]
 * @returns {string}
 */
export function subjectFrom(text, limit = 80) {
    const clean = String(text || '').replace(/\s+/g, ' ').trim();
    // The first sentence, and the next while it is as short as a greeting.
    const sentence = (/^(.{20,}?[.!?])(\s|$)/.exec(clean) || [null, clean])[1];
    const chars = Array.from(sentence);
    if (chars.length <= limit) return sentence;
    const cut = chars.slice(0, limit).join('');
    const space = cut.lastIndexOf(' ');
    return `${(space > limit / 2 ? cut.slice(0, space) : cut).replace(/[\s,;:]+$/, '')}…`;
}

const LETTERS = { l: 'link', i: 'issue', d: 'decision', a: 'action' };

/**
 * The selection shortcut a keydown means, or null: L link, I create issue, D decision, A action item
 * (no modifier), Shift+Up and Shift+Down extend the selection. Never while the reader types in a
 * field (*kind* 'typing', transcript-review-rules.targetKind), nor during an IME composition.
 * @param {{key: string, ctrlKey?: boolean, shiftKey?: boolean, altKey?: boolean, metaKey?: boolean,
 *          isComposing?: boolean}} event
 * @param {'typing'|'control'|'other'} kind
 * @returns {string|null}
 */
export function selectionKeyFor(event, kind) {
    if (event.isComposing || kind === 'typing' || event.ctrlKey || event.metaKey || event.altKey) return null;
    if (event.shiftKey && event.key === 'ArrowUp') return 'extendUp';
    if (event.shiftKey && event.key === 'ArrowDown') return 'extendDown';
    if (event.shiftKey) return null;
    return LETTERS[String(event.key || '').toLowerCase()] || null;
}

if (typeof window !== 'undefined') {
    window.spTranscriptSelect = {
        codePointsBefore, codeLength, partOf, partsOf, coveredNumbers, partsLabel, subjectFrom, selectionKeyFor,
    };
}
