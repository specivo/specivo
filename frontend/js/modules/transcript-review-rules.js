/* The pure rules of the transcript player and review mode: no DOM writes, no requests.

   - timedPassages / passageAt: which passage the recording is in at a time (follow mode);
     needsNextPage: whether that passage may be on a page not loaded yet.
   - targetKind / shortcutFor: which keyboard shortcut a key press means, and that the plain keys
     (Space, arrows, Enter, ?) never fire while the reader types in a field; the Ctrl ones and Esc do.
   - codePoints: a textarea's cursor (UTF-16 units) as the code point offset a split sends.
   - clockText, fill: a time as text, a translated message with its %(name)s values.

   window.spTranscriptReview exposes them for the E2E tests (tests/e2e/test_transcript_review.py),
   which run them in a page with page.evaluate: the frontend has no JavaScript test runner. */

/**
 * @typedef {{number: number, start: number, end: number|null}} TimedPassage
 *   A passage with its start and end in seconds of the recording (the media offset included).
 */

/**
 * The passages that have a start time, by start (reading order breaks ties).
 * @param {Array<{number: number, start: number|null, end: number|null}>} entries in reading order
 * @returns {TimedPassage[]}
 */
export function timedPassages(entries) {
    return entries
        .map((entry, index) => ({ ...entry, index }))
        .filter((entry) => entry.start !== null && entry.start !== undefined && !Number.isNaN(entry.start))
        .sort((a, b) => a.start - b.start || a.index - b.index)
        .map(({ number, start, end }) => ({ number, start, end: end === undefined ? null : end }));
}

/**
 * The index in *timed* of the passage being played at *seconds*: the last one that started by then.
 * -1 before the first start, and after the end of the last passage when it has one. A gap between
 * two passages keeps the earlier one, so the highlight does not flicker through short silences.
 * @param {TimedPassage[]} timed sorted by start (timedPassages)
 * @param {number} seconds
 * @returns {number}
 */
export function passageAt(timed, seconds) {
    let low = 0;
    let high = timed.length - 1;
    let found = -1;
    while (low <= high) {
        const mid = (low + high) >> 1;
        if (timed[mid].start <= seconds) {
            found = mid;
            low = mid + 1;
        } else {
            high = mid - 1;
        }
    }
    if (found === timed.length - 1 && found >= 0) {
        const last = timed[found];
        if (last.end !== null && seconds >= last.end) return -1;
    }
    return found;
}

/**
 * Whether the passage played at *seconds* may be on a later page than the loaded *timed* passages: the
 * time is at or past the start of the last one (the transcript runs in time order, so a later page starts
 * no earlier). False when no loaded passage has a time: a transcript without times is not paged through.
 * @param {TimedPassage[]} timed the loaded passages, sorted by start (timedPassages)
 * @param {number} seconds
 * @returns {boolean}
 */
export function needsNextPage(timed, seconds) {
    if (!timed.length) return false;
    return seconds >= timed[timed.length - 1].start;
}

const TEXT_INPUTS = new Set(['', 'text', 'search', 'email', 'url', 'tel', 'password', 'number', 'date',
    'time', 'datetime-local', 'month', 'week']);

/**
 * What a key press lands in: 'typing' (a text field, a textarea, a select, editable content, and the
 * native player or a slider, which use Space and the arrows themselves), 'control' (a button, link or
 * summary, where Space and Enter already mean something), or 'other'.
 * @param {Element|null} el
 * @returns {'typing'|'control'|'other'}
 */
export function targetKind(el) {
    if (!el || !el.tagName) return 'other';
    const tag = el.tagName.toLowerCase();
    if (tag === 'textarea' || tag === 'select' || tag === 'audio' || tag === 'video' || el.isContentEditable) {
        return 'typing';
    }
    if (tag === 'input') {
        const type = (el.getAttribute('type') || '').toLowerCase();
        return TEXT_INPUTS.has(type) || type === 'range' ? 'typing' : 'control';
    }
    if (tag === 'button' || tag === 'a' || tag === 'summary') return 'control';
    return 'other';
}

function chord(event) {
    const key = (event.key || '').toLowerCase();
    if (key === 'enter' && (event.ctrlKey || event.metaKey) && !event.shiftKey && !event.altKey) return 'save';
    if (!event.ctrlKey || !event.shiftKey || event.altKey || event.metaKey) return null;
    if (key === 's' || event.code === 'KeyS') return 'split';
    if (key === 'm' || event.code === 'KeyM') return 'merge';
    return null;
}

const PLAIN = { ' ': 'play', Spacebar: 'play', ArrowUp: 'prev', ArrowDown: 'next', Enter: 'edit', '?': 'help' };

/**
 * The shortcut a keydown means, or null.
 * Ctrl+Enter save, Ctrl+Shift+S split, Ctrl+Shift+M merge and Esc cancel work everywhere, typing
 * included. Space play or pause, Up and Down previous or next passage, Enter edit and ? help work only
 * outside fields; Space and Enter also leave buttons and links alone. Shift+Up and Shift+Down are the
 * selection's (transcript-select-rules.js).
 * @param {{key: string, code?: string, ctrlKey?: boolean, shiftKey?: boolean, altKey?: boolean,
 *          metaKey?: boolean, isComposing?: boolean}} event
 * @param {'typing'|'control'|'other'} kind targetKind of the event's target
 * @returns {string|null}
 */
export function shortcutFor(event, kind) {
    if (event.isComposing) return null;
    const combined = chord(event);
    if (combined) return combined;
    if (event.key === 'Escape') return 'cancel';
    if (kind === 'typing' || event.ctrlKey || event.metaKey || event.altKey) return null;
    // Shift+Up and Shift+Down extend the passage selection (transcript-select-rules.selectionKeyFor).
    if (event.shiftKey && (event.key === 'ArrowUp' || event.key === 'ArrowDown')) return null;
    const action = PLAIN[event.key] || null;
    if (kind === 'control' && (action === 'play' || action === 'edit')) return null;
    return action;
}

/**
 * The code point offset of UTF-16 index *index* in *text* (what a split's `at` counts).
 * @param {string} text
 * @param {number} index
 * @returns {number}
 */
export function codePoints(text, index) {
    return Array.from(text.slice(0, Math.max(index, 0))).length;
}

/**
 * Seconds as "4:05", or "1:04:05" from an hour on (as the server writes passage times).
 * @param {number} seconds
 * @returns {string}
 */
export function clockText(seconds) {
    const total = Math.max(Math.floor(Number(seconds) || 0), 0);
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = String(total % 60).padStart(2, '0');
    return hours ? `${hours}:${String(minutes).padStart(2, '0')}:${secs}` : `${minutes}:${secs}`;
}

/**
 * A translated message with its "%(name)s" placeholders replaced (the values are plain text).
 * @param {string} message
 * @param {Object<string, string|number>} values
 * @returns {string}
 */
export function fill(message, values) {
    return String(message || '').replace(/%\((\w+)\)s/g, (whole, name) => (name in values ? String(values[name]) : whole));
}

if (typeof window !== 'undefined') {
    window.spTranscriptReview = { timedPassages, passageAt, needsNextPage, targetKind, shortcutFor, codePoints, clockText, fill };
}
