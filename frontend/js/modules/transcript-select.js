/* Meeting page: selecting passages, the selection toolbar and its dialogs, the passage markers, and
   "Create issue" on the Summary and outcomes tab.

   Selecting (pages/meetings/_selection.html; only for readers offered an action):
   - A click on a passage selects it; Shift+click extends the selection to the passage clicked;
     Ctrl+click (Cmd+click on a Mac) adds the passage as another range of the same meeting.
   - Dragging over the words selects them: a span inside one passage, or a range from a word in one
     passage to a word in a later one. Ctrl or Cmd held while dragging adds the range.
   - Keyboard: Shift+Up and Shift+Down extend the selection from the focused passage; "Add to
     selection" (the toolbar, or a passage's menu) starts another range; Esc clears it.
   - Each passage's menu button (one shared menu, moved next to it) selects it, adds it, or opens an
     action for it; L, I, D and A on a focused passage do the same as the toolbar's buttons.
   Offsets are code points of the passage's stored text: the text element holds exactly that text as
   one text node, and offsets are counted over it, never over rendered HTML.

   The dialogs post the selection as `parts` to the meetings REST routes (passage-links/,
   excerpt-issue/, decisions/, action-items/), which check every right again; then the passages are
   redrawn from the server with their new markers. A marker expands a panel under the passage's text
   that lists what cites it (a disclosure: in the flow, it pushes the next passages down and stays
   open until its marker or Esc closes it); on links the rule or a model made it offers Confirm and
   Reject, on deliberate ones Remove. The passage menu opens in the flow under the text too: neither
   ever covers the transcript. Every text from the page or the server is set with textContent. */

import { apiErrorMessage } from '../lib/api-error';
import { initSubject, offerSubject } from '../lib/chat-forms';
import { PASSAGE_CONTROLS, markCurrent } from './transcript';
import { redraw } from './transcript-review';
import { fill, targetKind } from './transcript-review-rules';
import {
    MAX_RANGES, codeLength, codePointsBefore, coveredNumbers, partsLabel, partsOf, selectionKeyFor, subjectFrom,
} from './transcript-select-rules';

const PASSAGE = '.sp-transcript-passage[data-passage]';
const TEXT = '.sp-transcript-text';
const SELECTED = 'sp-transcript-selected';
const INTERACTIVE = PASSAGE_CONTROLS;
/** Passages redrawn at once (the transcript partial's limit); more than a few batches reloads the page. */
const REDRAW_BATCH = 20;
const REDRAW_MAX = 100;

const state = {
    box: null,
    list: null,
    api: '',
    meetingUrl: '',
    i18n: {},
    bar: null,
    menu: null,
    /** Where the shared menu lives while closed: never inside a passage a redraw replaces. */
    menuHome: null,
    menuButton: null,
    /** @type {Array<{anchor: number, head: number, start: number|null, end: number|null}>} */
    ranges: [],
    adding: false,
    textJustSelected: false,
    busy: false,
    /** Set while a dialog's result is announced instead of the selection. */
    quiet: false,
    announced: '',
    announceTimer: 0,
};

function t(key, values = {}) {
    return fill(state.i18n[key] || '', values);
}

function say(message, error = false) {
    const out = document.querySelector('[data-sp-review-message]');
    if (!out) return;
    out.classList.toggle('sp-review-message-error', error);
    out.textContent = '';
    out.append(document.createTextNode(message || ''));
}

function numberOf(item) {
    return Number(item.getAttribute('data-passage'));
}

function passages() {
    return state.list ? Array.from(state.list.querySelectorAll(PASSAGE)) : [];
}

function passageText(item) {
    const el = item && item.querySelector(TEXT);
    return el ? el.textContent : '';
}

function pageMaps() {
    const all = passages();
    const order = new Map();
    const lengths = new Map();
    all.forEach((item, index) => {
        const number = numberOf(item);
        order.set(number, index);
        lengths.set(number, codeLength(passageText(item)));
    });
    return { all, order, lengths, numbers: all.map(numberOf) };
}

// ---------------------------------------------------------------------------
// The selection and the toolbar
// ---------------------------------------------------------------------------

function currentParts() {
    const { order, lengths } = pageMaps();
    return partsOf(state.ranges, order, lengths);
}

function paint() {
    const { numbers } = pageMaps();
    const taken = new Set(coveredNumbers(state.ranges, numbers));
    passages().forEach((item) => item.classList.toggle(SELECTED, taken.has(numberOf(item))));
    const parts = currentParts();
    const summary = state.bar.querySelector('[data-sp-select-summary]');
    if (!parts.length) {
        state.bar.hidden = true;
        summary.textContent = '';
    } else {
        state.bar.hidden = false;
        const single = parts.length === 1 && (parts[0].to === undefined || parts[0].to === parts[0].from);
        summary.textContent = t(single ? 'one' : 'many', { list: partsLabel(parts) });
    }
    const add = state.bar.querySelector('[data-sp-select-do="add"]');
    if (add) add.setAttribute('aria-pressed', state.adding ? 'true' : 'false');
    document.body.classList.toggle('sp-has-selection', parts.length > 0);
    markForReaders(taken);
    if (parts.length) {
        document.documentElement.style.setProperty('--sp-select-bar-h', `${state.bar.offsetHeight}px`);
    }
    announce(parts.length ? summary.textContent : '');
}

/** A selected passage says so to screen readers too, not by its colour alone. */
function markForReaders(taken) {
    passages().forEach((item) => {
        const meta = item.querySelector('.sp-transcript-meta');
        const mark = meta && meta.querySelector('[data-sp-selected-mark]');
        if (taken.has(numberOf(item)) && meta && !mark) {
            const span = document.createElement('span');
            span.className = 'sp-visually-hidden';
            span.setAttribute('data-sp-selected-mark', '');
            span.textContent = t('selected');
            meta.prepend(span);
        } else if (!taken.has(numberOf(item)) && mark) {
            mark.remove();
        }
    });
}

/** Say what is selected once the reader stops changing it (a held Shift+arrow says it once). */
function announce(text) {
    window.clearTimeout(state.announceTimer);
    if (state.quiet || !text || text === state.announced) {
        state.announced = text;
        return;
    }
    state.announceTimer = window.setTimeout(() => {
        state.announced = text;
        say(text);
    }, 300);
}

function setRanges(ranges) {
    state.ranges = ranges.slice(-MAX_RANGES);
    if (ranges.length > MAX_RANGES) say(t('tooMany'), true);
    state.adding = false;
    paint();
}

function addRange(range) {
    setRanges([...state.ranges, range]);
}

function clearSelection(announce = true) {
    if (!state.ranges.length && !state.adding) return false;
    state.ranges = [];
    state.adding = false;
    paint();
    if (announce) say(t('cleared'));
    return true;
}

function wholePassage(number) {
    return { anchor: number, head: number, start: null, end: null };
}

/** A search shows only matching passages: a range between two of them would cite the ones in between. */
function searching() {
    const clear = state.box && state.box.querySelector('[data-sp-transcript-clear]');
    return Boolean(clear && !clear.hidden);
}

/** *range* with its head moved to passage *number*: an offset stays only at the end it belonged to. */
function withHead(range, number) {
    const { order } = pageMaps();
    const forward = order.get(range.anchor) <= order.get(number);
    const wasForward = order.get(range.anchor) <= order.get(range.head);
    return { ...range, head: number, start: forward && wasForward ? range.start : null, end: null };
}

function selectPassage(item, mode) {
    const number = numberOf(item);
    if (mode === 'add' || state.adding || (mode === 'extend' && searching())) {
        addRange(wholePassage(number));
        return;
    }
    if (mode === 'extend' && state.ranges.length) {
        const ranges = state.ranges.slice();
        const last = withHead(ranges[ranges.length - 1], number);
        if (last.anchor === number) last.start = null;
        ranges[ranges.length - 1] = last;
        setRanges(ranges);
        return;
    }
    const only = state.ranges.length === 1 ? state.ranges[0] : null;
    if (only && only.anchor === number && only.head === number && only.start === null && only.end === null) {
        clearSelection();
        return;
    }
    setRanges([wholePassage(number)]);
}

function isSelected(item) {
    return item.classList.contains(SELECTED);
}

/** Extend the selection one passage up or down from the focused one; a focused passage outside it starts anew. */
function extend(step) {
    const all = passages();
    const focused = document.activeElement && document.activeElement.closest(PASSAGE);
    const from = focused && state.list.contains(focused) ? focused : state.list.querySelector(`${PASSAGE}[aria-current]`);
    if (!from) return false;
    if (state.adding) {
        // "Add to selection": the first Shift+arrow adds the focused passage itself.
        addRange(wholePassage(numberOf(from)));
        return true;
    }
    const next = all[Math.min(Math.max(all.indexOf(from) + step, 0), all.length - 1)];
    let ranges = isSelected(from) ? state.ranges.slice() : [wholePassage(numberOf(from))];
    if (next && next !== from) {
        if (searching()) {
            // Only the matches are on the page: each one is its own range.
            ranges.push(wholePassage(numberOf(next)));
        } else {
            ranges[ranges.length - 1] = withHead(ranges[ranges.length - 1], numberOf(next));
        }
    }
    ranges = ranges.slice(-MAX_RANGES);
    state.ranges = ranges;
    state.adding = false;
    paint();
    if (next) markCurrent(next, { scroll: 'nearest' });
    return true;
}

// ---------------------------------------------------------------------------
// Text selections (a span inside a passage, or words across passages)
// ---------------------------------------------------------------------------

/** The passage and code point offset of a DOM boundary point inside a passage's text; null outside one. */
function pointIn(node, offset) {
    const el = node && (node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement);
    const text = el && el.closest(TEXT);
    const item = el && el.closest(PASSAGE);
    if (!item || !state.list.contains(item)) return null;
    if (!text) {
        // In the header (speaker, time, tools), before the words: none of them yet.
        const words = item.querySelector(TEXT);
        const before = words && (node.compareDocumentPosition(words) & Node.DOCUMENT_POSITION_FOLLOWING);
        return { item, at: before ? 0 : null };
    }
    const before = document.createRange();
    before.selectNodeContents(text);
    try {
        before.setEnd(node, offset);
    } catch (_e) {
        return { item, at: null };
    }
    return { item, at: codePointsBefore(text.textContent, before.toString().length) };
}

function rangeFromTextSelection() {
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed || !selection.rangeCount) return null;
    const dom = selection.getRangeAt(0);
    const a = pointIn(dom.startContainer, dom.startOffset);
    const b = pointIn(dom.endContainer, dom.endOffset);
    if (!a || !b) return null;
    const range = trimEdges(a.item, a.at, b.item, b.at);
    if (range.anchor === range.head && range.start !== null && range.end !== null && range.end <= range.start) {
        return null;
    }
    return range;
}

/** A drag that starts after a passage's last letter or stops before one's first takes none of its words. */
function trimEdges(firstItem, startAt, lastItem, endAt) {
    let first = firstItem;
    let last = lastItem;
    let start = startAt;
    let end = endAt;
    if (first !== last && start !== null && start >= codeLength(passageText(first))) {
        first = nextPassage(first) || first;
        start = null;
    }
    if (first !== last && end === 0) {
        last = previousPassage(last) || last;
        end = null;
    }
    return { anchor: numberOf(first), head: numberOf(last), start, end };
}

function nextPassage(item) {
    const next = item.nextElementSibling;
    return next && next.matches(PASSAGE) ? next : null;
}

function previousPassage(item) {
    const previous = item.previousElementSibling;
    return previous && previous.matches(PASSAGE) ? previous : null;
}

function onMouseUp(event) {
    // Shift+click extends the passages (onListClick); the words the browser selects with it are not the selection.
    if (event.button !== 0 || event.shiftKey || event.target.closest(INTERACTIVE)) return;
    const range = rangeFromTextSelection();
    if (!range) return;
    // The click that follows this mouseup belongs to the drag, not to a passage.
    state.textJustSelected = true;
    window.setTimeout(() => { state.textJustSelected = false; }, 0);
    if (event.ctrlKey || event.metaKey || state.adding) addRange(range);
    else setRanges([range]);
}

function onListClick(event) {
    if (state.textJustSelected) {
        state.textJustSelected = false;
        return;
    }
    if (event.target.closest(INTERACTIVE)) return;
    const item = event.target.closest(PASSAGE);
    if (!item || !state.list.contains(item)) return;
    let mode = 'replace';
    if (event.shiftKey) mode = 'extend';
    else if (event.ctrlKey || event.metaKey) mode = 'add';
    if (mode === 'extend') {
        // Shift+click also makes the browser select text: the passages are the selection, not the words.
        const selection = window.getSelection();
        if (selection) selection.removeAllRanges();
    }
    selectPassage(item, mode);
}

// ---------------------------------------------------------------------------
// The shared passage menu and the markers' panels
// ---------------------------------------------------------------------------

function closeMenu(focusButton = false) {
    if (!state.menu || state.menu.hidden) return false;
    state.menu.hidden = true;
    state.menuHome.append(state.menu);
    const button = state.menuButton;
    state.menuButton = null;
    if (button) {
        button.setAttribute('aria-expanded', 'false');
        if (focusButton && button.isConnected) button.focus();
    }
    return true;
}

function openMenu(button) {
    if (state.menuButton === button && !state.menu.hidden) {
        closeMenu(true);
        return;
    }
    closeMenu();
    // Under the passage's text, in the flow: an open menu never covers the next passages.
    const item = button.closest(PASSAGE);
    const text = item && item.querySelector(TEXT);
    (text || button).after(state.menu);
    state.menu.hidden = false;
    state.menuButton = button;
    button.setAttribute('aria-expanded', 'true');
    const first = state.menu.querySelector('button');
    if (first) first.focus();
}

/** Expand or collapse a marker's panel; the focus stays on the marker (a disclosure). */
function togglePanel(button, open) {
    const panel = document.getElementById(button.getAttribute('aria-controls'));
    if (!panel) return;
    button.setAttribute('aria-expanded', open ? 'true' : 'false');
    panel.hidden = !open;
}

/** The marker of the open panel the focus is in or on, if any. */
function focusedOpenMarker(target) {
    if (!target) return null;
    const marker = target.closest('[data-sp-cite-toggle]');
    if (marker) return marker.getAttribute('aria-expanded') === 'true' ? marker : null;
    const panel = target.closest('[data-sp-cite-panel]');
    return panel ? document.querySelector(`[data-sp-cite-toggle][aria-controls="${panel.id}"]`) : null;
}

// ---------------------------------------------------------------------------
// Requests and redrawing
// ---------------------------------------------------------------------------

async function send(method, path, body) {
    const opts = { method, credentials: 'same-origin', headers: { Accept: 'application/json' } };
    if (body !== undefined) {
        opts.headers['Content-Type'] = 'application/json';
        opts.body = JSON.stringify(body);
    }
    let response;
    try {
        response = await window.spFetch(state.api + path, opts);
    } catch (_e) {
        return { ok: false, status: 0, data: null };
    }
    let data = null;
    if ((response.headers.get('content-type') || '').includes('json')) {
        try { data = await response.json(); } catch (_e) { /* no body */ }
    }
    return { ok: response.ok, status: response.status, data };
}

function errorOf(result) {
    if (result.status === 401) return t('signedOut');
    return result.data ? apiErrorMessage(result.data, t('failed')) : t('failed');
}

/** Redraw passages *numbers* with their new markers; a long run reloads the page instead. */
async function redrawNumbers(numbers) {
    closeMenu();
    const wanted = numbers.filter((n) => document.getElementById(`p${n}`));
    if (!wanted.length) return;
    if (wanted.length > REDRAW_MAX) {
        window.location.reload();
        return;
    }
    try {
        for (let i = 0; i < wanted.length; i += REDRAW_BATCH) {
            await redraw(wanted.slice(i, i + REDRAW_BATCH));
        }
    } catch (_e) {
        window.location.reload();
        return;
    }
    state.quiet = true;
    paint();
    state.quiet = false;
}

/** The passage numbers parts like "3-5,9" (data-parts) take in, from the passages on the page. */
function numbersOfParts(text) {
    const { numbers } = pageMaps();
    const ranges = String(text || '').replace(/[p\s]/g, '').split(',').filter(Boolean).map((chunk) => {
        const [a, b] = chunk.split('-').map(Number);
        return { anchor: a, head: Number.isNaN(b) || b === undefined ? a : b, start: null, end: null };
    });
    return coveredNumbers(ranges, numbers);
}

// ---------------------------------------------------------------------------
// Dialogs
// ---------------------------------------------------------------------------

/** The words of the selection as shown on the page: parts joined with " … ". */
function selectionWords(parts) {
    const { all, order } = pageMaps();
    return parts.map((part) => {
        const first = order.get(part.from);
        const last = part.to !== undefined ? order.get(part.to) : first;
        const words = [];
        for (let i = first; i <= last; i += 1) {
            let chars = Array.from(passageText(all[i]));
            const number = numberOf(all[i]);
            const endAt = number === (part.to !== undefined ? part.to : part.from) && part.end_offset !== undefined
                ? part.end_offset : chars.length;
            const startAt = number === part.from && part.start_offset !== undefined ? part.start_offset : 0;
            chars = chars.slice(startAt, endAt);
            words.push(chars.join('').trim());
        }
        return words.filter(Boolean).join(' ');
    }).join(' … ');
}

function fieldOf(form, name) {
    return form.elements.namedItem(name);
}

function showError(dialog, message, field = null) {
    const out = dialog.querySelector('[data-sp-select-error]');
    dialog.querySelectorAll('[aria-invalid="true"]').forEach((el) => {
        el.removeAttribute('aria-invalid');
        const rest = (el.getAttribute('aria-describedby') || '').split(' ').filter((id) => id && id !== out.id);
        if (rest.length) el.setAttribute('aria-describedby', rest.join(' '));
        else el.removeAttribute('aria-describedby');
    });
    out.textContent = message || '';
    out.hidden = !message;
    if (field && field.setAttribute) {
        field.setAttribute('aria-invalid', 'true');
        if (out.id) {
            const ids = (field.getAttribute('aria-describedby') || '').split(' ').filter(Boolean);
            field.setAttribute('aria-describedby', [...ids, out.id].join(' '));
        }
        field.focus();
    }
}

const DIALOGS = { link: 'sp-select-link', issue: 'sp-select-issue', decision: 'sp-select-decision', action: 'sp-select-action' };

function openDialog(kind) {
    const dialog = document.getElementById(DIALOGS[kind]);
    if (!dialog) return false;
    const parts = currentParts();
    if (!parts.length) return false;
    closeMenu();
    const words = selectionWords(parts);
    const form = dialog.querySelector('form');
    if (!dialog.open) form.reset();
    dialog.spParts = parts;
    dialog.querySelector('[data-sp-select-quote]').textContent = words;
    dialog.querySelector('[data-sp-select-parts]').textContent = `(${partsLabel(parts)})`;
    dialog.querySelectorAll('[data-sp-select-prefill]').forEach((el) => {
        const kindOf = el.getAttribute('data-sp-select-prefill');
        el.value = kindOf === 'text' ? words : subjectFrom(words);
    });
    // Everybody who sees the issue reads its subject: words of the meeting only while they are copied.
    if (kind === 'issue') offerSubject(dialog, subjectFrom(words));
    clearAssignee(dialog);
    showError(dialog, '');
    const opener = document.activeElement;
    if (!dialog.open) dialog.showModal();
    dialog.spOpener = opener;
    const first = form.querySelector('input:not([type="hidden"]), select, textarea');
    if (first) first.focus();
    return true;
}

/** Act on *kind* for the selection, or for *item* when it is not in the selection. */
function act(kind, item = null) {
    if (item && !isSelected(item)) setRanges([wholePassage(numberOf(item))]);
    if (!state.ranges.length) {
        const focused = document.activeElement && document.activeElement.closest(PASSAGE);
        if (focused && state.list.contains(focused)) setRanges([wholePassage(numberOf(focused))]);
    }
    return openDialog(kind);
}

function clearAssignee(dialog) {
    const holder = dialog.querySelector('[data-sp-select-assignee]');
    if (!holder) return;
    holder.querySelector('[data-sp-select-assignee-value]').value = '';
    holder.querySelector('[data-sp-select-assignee-chosen]').hidden = true;
    holder.querySelector('[data-sp-select-assignee-name]').textContent = '';
}

function trimmed(form, name) {
    const field = fieldOf(form, name);
    return field ? String(field.value || '').trim() : '';
}

/** The request of dialog *kind*: [path, body, message for success] or {error, field}. */
const BUILD = {
    link(form, parts) {
        const target = trimmed(form, 'target');
        if (!target) return { error: t('needTarget'), field: fieldOf(form, 'target') };
        return ['passage-links/', { parts, target, link_type: fieldOf(form, 'link_type').value },
            (data) => t('linked', { ref: data.target_ref })];
    },
    issue(form, parts) {
        const subject = trimmed(form, 'subject');
        if (!subject) return { error: t('needText'), field: fieldOf(form, 'subject') };
        const body = {
            parts,
            subject,
            tracker_id: Number(fieldOf(form, 'tracker_id').value),
            copy_quote: Boolean(fieldOf(form, 'copy_quote').checked),
        };
        const assignee = trimmed(form, 'assigned_to_id');
        if (assignee) body.assigned_to_id = Number(assignee);
        // A meeting with redactions gets only the link: say so, whatever the box said.
        return ['excerpt-issue/', body, (data) => t(
            data.quote_not_copied_reason === 'meeting_has_redactions' ? 'issueCreatedNoQuote' : 'issueCreated',
            { ref: data.issue_ref },
        )];
    },
    decision(form, parts) {
        const title = trimmed(form, 'title');
        if (!title) return { error: t('needText'), field: fieldOf(form, 'title') };
        const statement = trimmed(form, 'statement');
        if (!statement) return { error: t('needText'), field: fieldOf(form, 'statement') };
        const body = { parts, title, statement, status: fieldOf(form, 'status').value };
        const rationale = trimmed(form, 'rationale');
        if (rationale) body.rationale = rationale;
        return ['decisions/', body, () => t('decided')];
    },
    action(form, parts) {
        const text = trimmed(form, 'text');
        if (!text) return { error: t('needText'), field: fieldOf(form, 'text') };
        const body = { parts, text };
        const assignee = trimmed(form, 'assignee');
        if (assignee.startsWith('u:')) body.assignee_id = Number(assignee.slice(2));
        if (assignee.startsWith('e:')) body.assignee_external_id = Number(assignee.slice(2));
        const due = trimmed(form, 'due_date');
        if (due) body.due_date = due;
        return ['action-items/', body, () => t('itemAdded')];
    },
};

async function submitDialog(dialog) {
    if (state.busy) return;
    const kind = dialog.getAttribute('data-sp-select-dialog');
    const form = dialog.querySelector('form');
    const parts = dialog.spParts || [];
    const built = BUILD[kind](form, parts);
    if (!Array.isArray(built)) {
        showError(dialog, built.error, built.field);
        return;
    }
    const [path, body, success] = built;
    state.busy = true;
    const submit = form.querySelector('[type="submit"]');
    submit.disabled = true;
    try {
        const result = await send('POST', path, body);
        if (!result.ok) {
            const first = result.data && result.data.errors && result.data.errors[0];
            const field = first && first.field ? fieldOf(form, first.field) : null;
            showError(dialog, errorOf(result), field && field.setAttribute ? field : null);
            return;
        }
        const covered = coveredNumbers(state.ranges, pageMaps().numbers);
        dialog.close();
        state.quiet = true;
        clearSelection(false);
        state.quiet = false;
        await redrawNumbers(covered);
        say(success(result.data || {}));
        const back = document.getElementById(`p${covered[0]}`);
        if (back) markCurrent(back, { scroll: null });
    } finally {
        state.busy = false;
        submit.disabled = false;
    }
}

// ---------------------------------------------------------------------------
// Marker actions: confirm, reject, remove
// ---------------------------------------------------------------------------

async function citationOp(button) {
    if (state.busy) return;
    const op = button.getAttribute('data-sp-cite-op');
    const id = button.getAttribute('data-link-id');
    const item = button.closest(PASSAGE);
    const numbers = numbersOfParts(button.closest('[data-parts]') && button.closest('[data-parts]').getAttribute('data-parts'));
    state.busy = true;
    try {
        const result = op === 'remove'
            ? await send('DELETE', `passage-links/${id}/`)
            : await send('POST', `passage-links/${id}/${op}/`);
        if (!result.ok) {
            say(errorOf(result), true);
            return;
        }
        const own = item ? [numberOf(item)] : [];
        const expanded = openPanelIds();
        await redrawNumbers(Array.from(new Set([...own, ...numbers])));
        reopenPanels(expanded);
        focusAfterCitationOp(item);
        say(t(op === 'confirm' ? 'confirmed' : op === 'reject' ? 'rejected' : 'removed'));
    } finally {
        state.busy = false;
    }
}

/** The ids of the open marker panels: a redraw brings the passages back collapsed. */
function openPanelIds() {
    return Array.from(document.querySelectorAll('[data-sp-cite-toggle][aria-expanded="true"]'))
        .map((marker) => marker.getAttribute('aria-controls'));
}

function reopenPanels(ids) {
    ids.forEach((id) => {
        const marker = document.querySelector(`[data-sp-cite-toggle][aria-controls="${id}"]`);
        if (marker) togglePanel(marker, true);
    });
}

/** After Confirm, Reject or Remove: the panel's next action, else its marker, else the passage. */
function focusAfterCitationOp(item) {
    const again = item && document.getElementById(item.id);
    if (!again) return;
    const marker = again.querySelector('[data-sp-cite-toggle]');
    const panel = marker && marker.getAttribute('aria-expanded') === 'true'
        ? document.getElementById(marker.getAttribute('aria-controls')) : null;
    const next = panel && panel.querySelector('[data-sp-cite-op]');
    if (next) next.focus();
    else if (marker) marker.focus();
    else markCurrent(again, { scroll: null });
}

// ---------------------------------------------------------------------------
// Clicks and keys
// ---------------------------------------------------------------------------

function startAdding() {
    state.adding = true;
    paint();
    say(t('adding'));
    const parts = currentParts();
    const last = parts[parts.length - 1];
    const lastNumber = last ? (last.to !== undefined ? last.to : last.from) : null;
    const item = lastNumber !== null ? document.getElementById(`p${lastNumber}`) : null;
    const next = item && item.nextElementSibling && item.nextElementSibling.matches(PASSAGE) ? item.nextElementSibling : item;
    if (next) markCurrent(next, { scroll: 'nearest' });
}

function onDo(button) {
    const what = button.getAttribute('data-sp-select-do');
    const fromMenu = state.menu.contains(button);
    const item = fromMenu && state.menuButton ? state.menuButton.closest(PASSAGE) : null;
    if (fromMenu) closeMenu(true);
    if (what === 'clear') {
        clearSelection();
        return;
    }
    if (what === 'add') {
        if (state.adding) {
            state.adding = false;
            paint();
        } else {
            startAdding();
        }
        return;
    }
    if (what === 'select' && item) {
        setRanges([wholePassage(numberOf(item))]);
        return;
    }
    if (what === 'add-passage' && item) {
        addRange(wholePassage(numberOf(item)));
        return;
    }
    act(what, item);
}

function onDocumentClick(event) {
    const doer = event.target.closest('[data-sp-select-do]');
    if (doer) {
        onDo(doer);
        return;
    }
    const menu = event.target.closest('[data-sp-select-menu]');
    if (menu) {
        openMenu(menu);
        return;
    }
    const marker = event.target.closest('[data-sp-cite-toggle]');
    if (marker) {
        closeMenu();
        togglePanel(marker, marker.getAttribute('aria-expanded') !== 'true');
        return;
    }
    const op = event.target.closest('[data-sp-cite-op]');
    if (op) {
        citationOp(op);
        return;
    }
    const clear = event.target.closest('[data-sp-select-assignee-clear]');
    if (clear) {
        const dialog = clear.closest('dialog');
        clearAssignee(dialog);
        const input = dialog.querySelector('#sp-select-issue-assignee');
        if (input) input.focus();
        return;
    }
    if (!event.target.closest('[data-sp-select-passage-menu]')) closeMenu();
}

const KEY_ACTIONS = { link: 'link', issue: 'issue', decision: 'decision', action: 'action' };

/** Esc: collapse the panel the focus is in or on, or close the menu, else clear the selection; whether it did anything. */
function onEscape(target) {
    if (document.querySelector('dialog[open]')) return false;
    const marker = focusedOpenMarker(target);
    if (marker) {
        togglePanel(marker, false);
        marker.focus();
        return true;
    }
    return closeMenu(true) || clearSelection();
}

/** What a selection key does; whether it did anything. */
function runKey(key, target) {
    if (key === 'extendUp') return extend(-1);
    if (key === 'extendDown') return extend(1);
    if (!KEY_ACTIONS[key] || !document.getElementById(DIALOGS[key])) return false;
    const focused = target.closest(PASSAGE);
    return act(KEY_ACTIONS[key], focused && !isSelected(focused) && !state.ranges.length ? focused : null);
}

function onKey(event) {
    if (event.defaultPrevented) return;
    const target = event.target instanceof Element ? event.target : null;
    if (event.key === 'Escape') {
        if (onEscape(target)) event.preventDefault();
        return;
    }
    if (!target || !target.closest('[data-sp-transcript], [data-sp-select-bar]')) return;
    if (document.querySelector('dialog[open]')) return;
    const key = selectionKeyFor(event, targetKind(target));
    if (key && runKey(key, target)) event.preventDefault();
}

function bindDialogs() {
    document.querySelectorAll('[data-sp-select-dialog]').forEach((dialog) => {
        dialog.querySelector('form').addEventListener('submit', (event) => {
            event.preventDefault();
            submitDialog(dialog);
        });
        dialog.addEventListener('input', () => showError(dialog, ''));
    });
    const issue = document.getElementById(DIALOGS.issue);
    if (issue) initSubject(issue);
    // The assignee picker (filterCombobox, pickEvent) names one member.
    document.addEventListener('sp-select-assignee-pick', (event) => {
        const dialog = event.target.closest('dialog');
        const holder = dialog && dialog.querySelector('[data-sp-select-assignee]');
        if (!holder || !event.detail) return;
        holder.querySelector('[data-sp-select-assignee-value]').value = String(event.detail.value || '');
        holder.querySelector('[data-sp-select-assignee-name]').textContent = event.detail.label || '';
        holder.querySelector('[data-sp-select-assignee-chosen]').hidden = !event.detail.value;
    });
}

// ---------------------------------------------------------------------------
// Summary and outcomes: an issue from an action item
// ---------------------------------------------------------------------------

function initOutcomes() {
    const config = document.querySelector('[data-sp-outcomes-config]');
    const dialog = document.querySelector('[data-sp-item-issue-dialog]');
    if (!config || !dialog) return;
    const api = config.getAttribute('data-api') || '';
    let i18n = {};
    try { i18n = JSON.parse(config.getAttribute('data-i18n') || '{}'); } catch (_e) { i18n = {}; }
    const form = dialog.querySelector('form');
    let current = null;
    document.addEventListener('click', (event) => {
        const opener = event.target.closest('[data-sp-item-issue-open]');
        if (!opener) return;
        current = opener;
        form.reset();
        form.elements.namedItem('subject').value = opener.getAttribute('data-text') || '';
        showError(dialog, '');
        dialog.showModal();
        dialog.spOpener = opener;
        form.elements.namedItem('tracker_id').focus();
    });
    form.addEventListener('submit', async (event) => {
        event.preventDefault();
        if (!current || state.busy) return;
        const subject = String(form.elements.namedItem('subject').value || '').trim();
        if (!subject) {
            showError(dialog, i18n.needText || '', form.elements.namedItem('subject'));
            return;
        }
        state.busy = true;
        state.api = state.api || api;
        try {
            const id = current.getAttribute('data-sp-item-issue-open');
            const body = { tracker_id: Number(form.elements.namedItem('tracker_id').value), subject };
            const result = await send('POST', `action-items/${id}/issue/`, body);
            if (!result.ok) {
                showError(dialog, result.data ? apiErrorMessage(result.data, i18n.failed) : i18n.failed);
                return;
            }
            const holder = current.closest('[data-sp-item-issue]');
            const link = document.createElement('a');
            link.href = window.spUrl ? window.spUrl(result.data.url) : result.data.url;
            link.textContent = result.data.issue_ref;
            link.setAttribute('data-testid', 'action-item-issue');
            dialog.spOpener = null;
            dialog.close();
            holder.replaceChildren(link);
            link.focus();
            say(fill(i18n.created || '', { ref: result.data.issue_ref }));
        } finally {
            state.busy = false;
        }
    });
}

// ---------------------------------------------------------------------------
// Start
// ---------------------------------------------------------------------------

export function initTranscriptSelect() {
    initOutcomes();
    const config = document.querySelector('[data-sp-select-config]');
    const box = document.querySelector('[data-sp-transcript]');
    if (!config || !box) return;
    state.box = box;
    state.list = box.querySelector('.sp-transcript-list');
    state.api = config.getAttribute('data-api') || '';
    state.meetingUrl = config.getAttribute('data-meeting-url') || '';
    try { state.i18n = JSON.parse(config.getAttribute('data-i18n') || '{}'); } catch (_e) { state.i18n = {}; }
    state.bar = document.querySelector('[data-sp-select-bar]');
    state.menu = document.querySelector('[data-sp-select-passage-menu]');
    if (!state.bar || !state.menu || !state.list) return;
    state.menuHome = state.menu.parentElement;
    state.list.addEventListener('mouseup', onMouseUp);
    state.list.addEventListener('click', onListClick);
    document.addEventListener('click', onDocumentClick);
    document.addEventListener('keydown', onKey);
    document.addEventListener('focusout', (event) => {
        if (state.menu.hidden || !state.menu.contains(event.target)) return;
        if (event.relatedTarget && !state.menu.contains(event.relatedTarget) && event.relatedTarget !== state.menuButton) {
            closeMenu();
        }
    });
    // New passages (the next page, a redraw) keep the selection's marks.
    document.body.addEventListener('htmx:afterSettle', () => paint());
    state.list.addEventListener('sp:transcript-loaded', () => paint());
    bindDialogs();
    paint();
}
