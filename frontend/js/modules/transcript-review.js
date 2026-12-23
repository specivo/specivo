/* Meeting page, Transcript tab: review mode, verification and the transcript's keyboard shortcuts.

   Review mode ([data-sp-review-toggle], people with manage_meetings only) shows each passage's tools
   (rendered by pages/meetings/_passage.html; at tablet and mobile width behind a per-passage menu button
   that expands them under the text, in the flow):
   - Edit opens the editor (pages/meetings/_review_editor.html) in the passage: the text, the speaker
     (the meeting's speakers or a new label). Save sends PATCH .../passages/{n}/ with what changed and
     the passage's lock_version.
   - Split at cursor sends POST .../split/ with the cursor as a code point offset (`at`) and, while the
     recording plays inside the passage, the time (`at_ms`). Merge with next sends POST .../merge/ (and
     asks before merging two speakers, `force`). Delete asks, then DELETE .../passages/{n}/.
   - After a change the passages it touched are redrawn from the server (the transcript partial with
     `numbers=`), so a split shows both parts at once; turns are marked again.
   - 409 (someone else saved first): the passage is redrawn with the current text, the editor stays open
     under it with the reader's own text and a notice, and the next Save carries the new lock_version.
   Mark verified / Remove verification (POST and DELETE .../verify/) and every change update the header
   ([data-sp-review-state]) without a reload: an edit of a verified transcript reads "Not verified".

   Keys (transcript-review-rules.js decides; none of the plain ones while typing): Space play or pause,
   Up and Down previous or next passage (past the last loaded one, the next page), Enter edit, Ctrl+Enter
   save, Esc cancel, Ctrl+Shift+S split, Ctrl+Shift+M merge, ? the shortcut list. The REST routes check
   manage_meetings themselves; the texts are set with textContent and the redrawn rows are the server's
   own escaped HTML. */

import { apiErrorMessage } from '../lib/api-error';
import { askConfirm } from './confirm-dialog';
import { hasNextPage, loadPassageAfter, markCurrent } from './transcript';
import { initTranscriptPlayer } from './transcript-player';
import { codePoints, fill, shortcutFor, targetKind } from './transcript-review-rules';

const PASSAGE = '.sp-transcript-passage[data-passage]';
const EDITING = 'sp-review-editing';

/** The page's review state; one per page. */
const state = {
    box: null,
    list: null,
    api: '',
    i18n: {},
    player: null,
    reviewing: false,
    editor: null,
    busy: false,
};

function t(key, values = {}) {
    return fill(state.i18n[key] || '', values);
}

function say(message, error = false) {
    const out = document.querySelector('[data-sp-review-message]');
    if (!out) return;
    out.classList.toggle('sp-review-message-error', error);
    // A new text node each time, so a repeated message is announced again.
    out.textContent = '';
    out.append(document.createTextNode(message || ''));
}

function numberOf(item) {
    return Number(item.getAttribute('data-passage'));
}

function passages() {
    return state.list ? Array.from(state.list.querySelectorAll(PASSAGE)) : [];
}

/** Send a review request; {ok, status, data} with the JSON answer (null for none). */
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
    if (response.status === 401) {
        // Signed out: keep the page (and any open edit) and say so, rather than reloading the text away.
        return { ok: false, status: 401, data: null };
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

function codeOf(result) {
    const first = result.data && result.data.errors && result.data.errors[0];
    return first ? first.code : '';
}

// ---------------------------------------------------------------------------
// Redrawing passages and the header
// ---------------------------------------------------------------------------

/** Mark where turns start again: the speaker is shown where it changes (search results: every row). */
function reflowTurns() {
    const clear = state.box.querySelector('[data-sp-transcript-clear]');
    const searching = clear && !clear.hidden;
    let previous = null;
    passages().forEach((item, index) => {
        const key = item.getAttribute('data-speaker-key') || '';
        const turn = searching || index === 0 || key !== previous;
        item.classList.toggle('sp-transcript-turn', turn);
        const speaker = item.querySelector('.sp-transcript-speaker');
        if (speaker) speaker.classList.toggle('sp-visually-hidden', !turn);
        previous = key;
    });
}

/** The server's rows of passages *numbers*, by number. */
async function fetchRows(numbers) {
    const base = state.box.getAttribute('data-url');
    const url = `${base}?${new URLSearchParams({ numbers: numbers.join(',') })}`;
    const response = await window.fetch(url, { credentials: 'same-origin', headers: { 'HX-Request': 'true' } });
    if (!response.ok || response.redirected) throw new Error('redraw');
    const holder = document.createElement('template');
    holder.innerHTML = await response.text();
    const rows = new Map();
    holder.content.querySelectorAll(PASSAGE).forEach((row) => rows.set(numberOf(row), row));
    return rows;
}

/**
 * Redraw passages *numbers* (in reading order) and drop *removed*; a passage not in the list yet goes
 * after the one before it in *numbers*. Returns the new rows by number. The selection
 * (transcript-select.js) redraws the passages a new link or outcome marks with it.
 */
export async function redraw(numbers, removed = []) {
    const rows = numbers.length ? await fetchRows(numbers) : new Map();
    let previous = null;
    numbers.forEach((number) => {
        const row = rows.get(number);
        const old = document.getElementById(`p${number}`);
        if (row && old) old.replaceWith(row);
        else if (row && previous) previous.after(row);
        previous = row || old || previous;
    });
    removed.forEach((number) => {
        const old = document.getElementById(`p${number}`);
        if (old) old.remove();
    });
    reflowTurns();
    return rows;
}

function formatDay(iso, zone) {
    const options = { day: 'numeric', month: 'short', year: 'numeric' };
    try {
        return window.spFormatDate(iso, { ...options, timeZone: zone });
    } catch (_e) {
        return window.spFormatDate(iso, options);
    }
}

/** Show the transcript's review status in the header; *who* and *at* for a verified one. */
function showStatus(status, who = null, at = null) {
    const holder = document.querySelector('[data-sp-review-state]');
    if (!holder || !status) return;
    const verified = status === 'verified';
    const badge = holder.querySelector('[data-testid="meeting-transcript"]');
    if (badge) {
        badge.textContent = holder.getAttribute(verified ? 'data-label-verified' : 'data-label-unverified');
        badge.setAttribute('data-status', verified ? 'verified' : 'imported');
        badge.classList.toggle('sp-meeting-badge-verified', verified);
        badge.classList.toggle('sp-meeting-badge-unverified', !verified);
    }
    const by = holder.querySelector('[data-sp-review-verified-by]');
    if (by) {
        if (verified && at) {
            by.textContent = fill(holder.getAttribute('data-verified-by'), {
                who: who || holder.getAttribute('data-someone'),
                date: formatDay(at, holder.getAttribute('data-zone') || 'UTC'),
            });
        }
        by.hidden = !(verified && at);
    }
    document.querySelectorAll('[data-sp-verify]').forEach((button) => {
        button.hidden = (button.getAttribute('data-sp-verify') === 'mark') === verified;
    });
}

// ---------------------------------------------------------------------------
// The editor
// ---------------------------------------------------------------------------

function speakerOption(select, item) {
    const id = item.getAttribute('data-speaker-id') || '';
    if (id && !select.querySelector(`option[value="${CSS.escape(id)}"]`)) {
        // A speaker made after the page was drawn (a new label): offer it under its name.
        const option = document.createElement('option');
        option.value = id;
        const name = item.querySelector('.sp-transcript-speaker');
        option.textContent = name ? name.textContent.trim() : id;
        select.insertBefore(option, select.querySelector('option[value="new"]'));
    }
    select.value = id;
}

/** Show *message* under the editor's fields and mark *field* invalid; no field clears it. */
function fieldError(editor, field, message = '') {
    const out = editor.error;
    [editor.text, editor.newLabel].forEach((el) => {
        el.removeAttribute('aria-invalid');
        el.setAttribute('aria-describedby', el.getAttribute('data-described') || '');
    });
    out.textContent = message;
    out.hidden = !field;
    if (!field) return;
    field.setAttribute('aria-invalid', 'true');
    field.setAttribute('aria-describedby', `${out.id} ${field.getAttribute('data-described') || ''}`.trim());
}

function dirty(editor) {
    return editor.text.value.trim() !== editor.original.text || editor.speaker.value !== editor.original.speakerId;
}

function closeEditor(focus = true) {
    const editor = state.editor;
    if (!editor) return;
    state.editor = null;
    editor.form.remove();
    const text = editor.item.querySelector('.sp-transcript-text');
    if (text) text.hidden = false;
    editor.item.classList.remove(EDITING);
    if (focus && editor.item.isConnected) editor.item.focus({ preventScroll: true });
}

/**
 * Open the editor in *item*. *kept* carries what the reader typed into a passage that changed under them
 * (a 409): it is put back, with the notice, under the passage's current text.
 */
function openEditor(item, kept = null) {
    if (state.busy && !kept) return;
    if (state.editor && state.editor.item === item) {
        state.editor.text.focus();
        return;
    }
    if (state.editor && dirty(state.editor)) {
        fieldError(state.editor, state.editor.text, t('saveFirst'));
        say(t('saveFirst'), true);
        state.editor.text.focus();
        return;
    }
    closeEditor(false);
    const template = document.querySelector('template[data-sp-review-editor]');
    if (!template) return;
    const form = template.content.firstElementChild.cloneNode(true);
    const editor = {
        item,
        form,
        text: form.querySelector('[data-sp-review-text]'),
        speaker: form.querySelector('[data-sp-review-speaker]'),
        newWrap: form.querySelector('[data-sp-review-new]'),
        newLabel: form.querySelector('[data-sp-review-new-label]'),
        conflict: form.querySelector('[data-sp-review-conflict]'),
        error: form.querySelector('[data-sp-review-error]'),
        original: null,
    };
    form.setAttribute('aria-label', fill(form.getAttribute('data-label') || '', { number: numberOf(item) }));
    const current = item.querySelector('.sp-transcript-text');
    const currentText = current ? current.textContent.trim() : '';
    speakerOption(editor.speaker, item);
    editor.original = { text: currentText, speakerId: editor.speaker.value };
    editor.text.value = currentText;
    if (kept) applyKept(editor, kept);
    else if (current) current.hidden = true;
    editor.newWrap.hidden = editor.speaker.value !== 'new';
    (current || item.lastElementChild).after(form);
    item.classList.add(EDITING);
    state.editor = editor;
    bindEditor(editor);
    editor.text.focus();
    editor.text.setSelectionRange(editor.text.value.length, editor.text.value.length);
}

/**
 * Put back what the reader had changed when someone else saved the passage first: only the fields they
 * changed (the rest show the other person's version), with the notice under the passage's current text.
 */
function applyKept(editor, kept) {
    if (kept.text !== null) editor.text.value = kept.text;
    if (kept.speaker !== null) {
        const { value, label, newLabel } = kept.speaker;
        if (value && !editor.speaker.querySelector(`option[value="${CSS.escape(value)}"]`)) {
            const option = document.createElement('option');
            option.value = value;
            option.textContent = label;
            editor.speaker.insertBefore(option, editor.speaker.querySelector('option[value="new"]'));
        }
        editor.speaker.value = value;
        editor.newLabel.value = newLabel;
    }
    editor.conflict.textContent = t('conflict');
    editor.conflict.hidden = false;
    const described = `${editor.conflict.id} ${editor.text.getAttribute('data-described') || ''}`.trim();
    editor.text.setAttribute('data-described', described);
    editor.text.setAttribute('aria-describedby', described);
}

function bindEditor(editor) {
    editor.form.addEventListener('submit', (event) => {
        event.preventDefault();
        save();
    });
    editor.form.querySelector('[data-sp-review-cancel]').addEventListener('click', () => closeEditor());
    editor.form.querySelector('[data-sp-review-split]').addEventListener('click', () => split());
    editor.speaker.addEventListener('change', () => {
        editor.newWrap.hidden = editor.speaker.value !== 'new';
    });
    [editor.text, editor.newLabel].forEach((field) => field.addEventListener('input', () => fieldError(editor, null)));
}

/** What Save sends: the changed text and/or speaker, null when nothing changed, a string for a problem. */
function changesOf(editor) {
    const body = { lock_version: Number(editor.item.getAttribute('data-lock')) };
    const text = editor.text.value.trim();
    if (text !== editor.original.text) body.text = text;
    const chosen = editor.speaker.value;
    if (chosen === 'new') {
        const label = editor.newLabel.value.trim();
        if (!label) return t('newLabel');
        body.speaker = label;
    } else if (chosen !== editor.original.speakerId) {
        body.speaker_id = chosen ? Number(chosen) : null;
    }
    return 'text' in body || 'speaker' in body || 'speaker_id' in body ? body : null;
}

/** Someone saved the passage first: show its current version and keep the reader's edit open under it. */
async function keepThroughConflict(editor) {
    const option = editor.speaker.selectedOptions[0];
    const kept = {
        text: editor.text.value.trim() !== editor.original.text ? editor.text.value : null,
        speaker: editor.speaker.value !== editor.original.speakerId
            ? { value: editor.speaker.value, label: option ? option.textContent : '', newLabel: editor.newLabel.value }
            : null,
    };
    const number = numberOf(editor.item);
    closeEditor(false);
    try {
        await redraw([number]);
    } catch (_e) { /* the old row stays; the next save tells */ }
    const item = document.getElementById(`p${number}`);
    if (!item) {
        say(t('failed'), true);
        return;
    }
    openEditor(item, kept);
    say(t('conflictShort'), true);
}

async function afterChange(data, message, focusNumber, editor = null) {
    if (!editor || state.editor === editor) closeEditor(false);
    try {
        await redraw(data.passages.map((p) => p.number), data.removed_numbers || []);
    } catch (_e) {
        window.location.reload();
        return;
    }
    showStatus(data.transcript_status);
    say(message);
    const item = document.getElementById(`p${focusNumber}`);
    if (item) markCurrent(item, { scroll: 'nearest' });
}

async function busy(work) {
    if (state.busy) return;
    state.busy = true;
    try {
        await work();
    } finally {
        state.busy = false;
    }
}

function save() {
    return busy(async () => {
        const editor = state.editor;
        if (!editor) return;
        const body = changesOf(editor);
        if (typeof body === 'string') {
            fieldError(editor, editor.newLabel, body);
            say(body, true);
            editor.newLabel.focus();
            return;
        }
        const number = numberOf(editor.item);
        if (body === null) {
            closeEditor();
            say(t('unchanged'));
            return;
        }
        const result = await send('PATCH', `passages/${number}/`, body);
        if (result.status === 409) {
            await keepThroughConflict(editor);
        } else if (!result.ok) {
            say(errorOf(result), true);
        } else {
            await afterChange(result.data, t('saved'), number, editor);
        }
    });
}

/** The recording's time in the passage's own clock (ms) while it plays inside *item*, else null. */
function playingAt(item) {
    const player = state.player;
    if (!player || !player.playing()) return null;
    const start = Number(item.getAttribute('data-start-ms'));
    const end = Number(item.getAttribute('data-end-ms'));
    if (!item.hasAttribute('data-start-ms') || !item.hasAttribute('data-end-ms')) return null;
    const offset = Number(state.box.getAttribute('data-media-offset')) || 0;
    const at = Math.round(player.media.currentTime * 1000) - offset;
    return at > start && at < end ? at : null;
}

function split() {
    return busy(async () => {
        const editor = state.editor;
        if (!editor) return;
        if (editor.text.value.trim() !== editor.original.text) {
            fieldError(editor, editor.text, t('splitUnsaved'));
            say(t('splitUnsaved'), true);
            editor.text.focus();
            return;
        }
        // The textarea shows the text trimmed, as stored, so its offsets are the stored text's.
        const body = {
            at: codePoints(editor.text.value, editor.text.selectionStart),
            lock_version: Number(editor.item.getAttribute('data-lock')),
        };
        const at = playingAt(editor.item);
        if (at !== null) body.at_ms = at;
        const number = numberOf(editor.item);
        const result = await send('POST', `passages/${number}/split/`, body);
        if (result.status === 409) {
            // Nothing was typed (a split needs the saved text): show the new version and ask to split again.
            if (state.editor === editor) closeEditor(false);
            await refocusAfterRedraw(number);
            say(t('splitConflict'), true);
        } else if (!result.ok) {
            say(errorOf(result), true);
        } else {
            const numbers = result.data.passages.map((p) => p.number);
            await afterChange(result.data, t('split', { first: numbers[0], second: numbers[1] }), number, editor);
        }
    });
}

/** Redraw passage *number* after a refusal and give it the focus the replaced row had. */
async function refocusAfterRedraw(number) {
    try {
        await redraw([number]);
    } catch (_e) { /* the old row stays */ }
    const item = document.getElementById(`p${number}`);
    if (item) markCurrent(item, { scroll: 'nearest' });
}

function editingOther(item) {
    const editor = state.editor;
    if (!editor) return false;
    if (editor.item !== item || dirty(editor)) {
        fieldError(editor, editor.text, t('saveFirst'));
        say(t('saveFirst'), true);
        editor.text.focus();
        return true;
    }
    closeEditor(false);
    return false;
}

function merge(item) {
    return busy(async () => {
        if (!item || editingOther(item)) return;
        const number = numberOf(item);
        const body = { lock_version: Number(item.getAttribute('data-lock')) };
        let result = await send('POST', `passages/${number}/merge/`, body);
        if (result.status === 422 && codeOf(result) === 'different_speakers' && askConfirm(t('forceMerge'))) {
            result = await send('POST', `passages/${number}/merge/`, { ...body, force: true });
        }
        if (!result.ok) {
            if (result.status === 409) await refocusAfterRedraw(number);
            if (codeOf(result) !== 'different_speakers') say(errorOf(result), true);
            return;
        }
        await afterChange(result.data, t('merged', { number }), number);
    });
}

function remove(item) {
    return busy(async () => {
        if (!item || editingOther(item)) return;
        const number = numberOf(item);
        if (!askConfirm(t('deleteConfirm', { number }))) return;
        const neighbour = item.nextElementSibling && item.nextElementSibling.matches(PASSAGE)
            ? item.nextElementSibling : item.previousElementSibling;
        const lock = item.getAttribute('data-lock');
        const result = await send('DELETE', `passages/${number}/?${new URLSearchParams({ lock_version: lock })}`);
        if (!result.ok) {
            if (result.status === 409) await refocusAfterRedraw(number);
            say(errorOf(result), true);
            return;
        }
        item.remove();
        reflowTurns();
        // An edit of a verified transcript takes the mark back (the answer has no body to say so).
        showStatus('imported');
        say(t('deleted', { number }));
        if (neighbour && neighbour.matches(PASSAGE)) markCurrent(neighbour, { scroll: 'nearest' });
    });
}

function verify(mark) {
    return busy(async () => {
        const result = await send(mark ? 'POST' : 'DELETE', 'verify/');
        if (!result.ok) {
            say(errorOf(result), true);
            return;
        }
        const data = result.data;
        showStatus(data.transcript_status, data.verified_by && data.verified_by.name, data.verified_at);
        say(t(mark ? 'verified' : 'unverified'));
        const other = document.querySelector(`[data-sp-verify="${mark ? 'remove' : 'mark'}"]`);
        if (other) other.focus();
    });
}

// ---------------------------------------------------------------------------
// Review mode, menus, the shortcut list
// ---------------------------------------------------------------------------

function setReviewing(on) {
    const toggle = document.querySelector('[data-sp-review-toggle]');
    if (!toggle) return;
    if (!on && state.editor && dirty(state.editor) && !askConfirm(t('discard'))) return;
    state.reviewing = on;
    toggle.setAttribute('aria-pressed', on ? 'true' : 'false');
    state.box.classList.toggle('sp-transcript-reviewing', on);
    // A click on a row does not jump in review mode (transcript.js), so its hint goes.
    document.querySelectorAll('[data-sp-row-hint]').forEach((hint) => { hint.hidden = on; });
    if (!on) {
        closeEditor(false);
        closeMenus();
    }
    say(t(on ? 'reviewOn' : 'reviewOff'));
}

function closeMenus(except = null) {
    document.querySelectorAll('[data-sp-review-menu][aria-expanded="true"]').forEach((button) => {
        if (button === except) return;
        button.setAttribute('aria-expanded', 'false');
        button.closest('[data-sp-review-tools]').classList.remove('sp-review-open');
    });
}

function toggleMenu(button) {
    const open = button.getAttribute('aria-expanded') !== 'true';
    closeMenus(button);
    button.setAttribute('aria-expanded', open ? 'true' : 'false');
    const tools = button.closest('[data-sp-review-tools]');
    tools.classList.toggle('sp-review-open', open);
    if (open) {
        const first = tools.querySelector('.sp-review-actions [data-sp-review-action], .sp-review-actions a');
        if (first) first.focus();
    }
}

/** Where the focus was when ? opened the shortcut list: Esc goes back there. */
let helpOpener = null;

function toggleHelp(force = null) {
    const button = document.querySelector('[data-sp-review-keys-toggle]');
    const panel = document.querySelector('[data-sp-review-keys]');
    if (!button || !panel) return;
    const open = force === null ? panel.hidden : force;
    if (open && panel.hidden) helpOpener = document.activeElement;
    panel.hidden = !open;
    button.setAttribute('aria-expanded', open ? 'true' : 'false');
}

function onToolClick(event) {
    const menu = event.target.closest('[data-sp-review-menu]');
    if (menu) {
        toggleMenu(menu);
        return;
    }
    const action = event.target.closest('[data-sp-review-action]');
    if (!action) return;
    const item = action.closest(PASSAGE);
    const tools = action.closest('[data-sp-review-tools]');
    const fromMenu = tools && tools.classList.contains('sp-review-open');
    closeMenus();
    // At tablet and mobile width the action was in the menu, now hidden: keep the focus on its button.
    if (fromMenu) tools.querySelector('[data-sp-review-menu]').focus();
    const name = action.getAttribute('data-sp-review-action');
    if (name === 'edit') openEditor(item);
    else if (name === 'merge') merge(item);
    else if (name === 'delete') remove(item);
}

// ---------------------------------------------------------------------------
// Keys
// ---------------------------------------------------------------------------

/** The passage keys act on: the one being edited, the one holding the focus, else the current one. */
function targetPassage() {
    if (state.editor) return state.editor.item;
    if (!state.list) return null;
    const focused = document.activeElement && document.activeElement.closest(PASSAGE);
    if (focused && state.list.contains(focused)) return focused;
    return state.list.querySelector(`${PASSAGE}[aria-current]`);
}

function chosenPassage() {
    if (state.editor) return state.editor.item;
    const focused = document.activeElement && document.activeElement.closest(PASSAGE);
    return focused && state.list && state.list.contains(focused) ? focused : null;
}

/** Up or Down: the previous or next passage; Down on the last loaded one loads the next page first. */
async function step(delta) {
    const all = passages();
    if (!all.length) return;
    const from = targetPassage();
    const index = from ? all.indexOf(from) : -1;
    if (index < 0 && delta < 0) return;
    let next = all[Math.min(Math.max(index + delta, 0), all.length - 1)];
    if (delta > 0 && next === from && hasNextPage(state.box)) next = await loadPassageAfter(state.box, from);
    if (next) markCurrent(next, { scroll: 'nearest' });
}

function inTranscript() {
    const active = document.activeElement;
    return Boolean(active && active.closest(SCOPE));
}

/** Where the focus goes when Esc closes the shortcut list from inside it: where ? was pressed, else its button. */
function helpReturnTarget() {
    const usable = helpOpener && helpOpener.isConnected && helpOpener !== document.body
        && !helpOpener.closest('.sp-review-keys-wrap');
    return usable ? helpOpener : document.querySelector('[data-sp-review-keys-toggle]');
}

/** Controls that answer Esc themselves (transcript-select.js): an open marker, its panel, the passage menu. */
const OWN_ESCAPE = '[data-sp-cite-toggle][aria-expanded="true"], [data-sp-cite-panel], [data-sp-select-passage-menu]';

/** Esc, nearest first: the shortcut list when the focus is in it, an open passage menu, what
    transcript-select.js closes (a marker's panel, its menu), the editor; last, the shortcut list,
    which sits in the flow and stays open, closed where the focus is. A modal dialog answers its own Esc. */
function cancel() {
    if (document.querySelector('dialog[open]')) return false;
    const active = document.activeElement;
    const panel = document.querySelector('[data-sp-review-keys]');
    const helpOpen = Boolean(panel && !panel.hidden);
    if (helpOpen && active && active.closest('.sp-review-keys-wrap')) {
        toggleHelp(false);
        helpReturnTarget().focus();
        return true;
    }
    const open = document.querySelector('[data-sp-review-menu][aria-expanded="true"]');
    if (open) {
        closeMenus();
        open.focus();
        return true;
    }
    if (active && active.closest(OWN_ESCAPE)) return false;
    if (state.editor) {
        if (!dirty(state.editor) || askConfirm(t('discard'))) closeEditor();
        return true;
    }
    if (helpOpen) {
        toggleHelp(false);
        return true;
    }
    return false;
}

function reviewing() {
    return state.reviewing && state.box !== null;
}

/** What each shortcut does; each answers whether it did something (the key's default is then prevented). */
const ACTIONS = {
    play() {
        if (!state.player) return false;
        state.player.togglePlay();
        return true;
    },
    prev() {
        if (!state.list || !inTranscript()) return false;
        step(-1);
        return true;
    },
    next() {
        if (!state.list || !inTranscript()) return false;
        step(1);
        return true;
    },
    edit() {
        const item = reviewing() && !state.editor ? targetPassage() : null;
        if (item) openEditor(item);
        return Boolean(item);
    },
    save() {
        if (!state.editor) return false;
        save();
        return true;
    },
    split() {
        if (!state.editor) return false;
        split();
        return true;
    },
    merge() {
        // Only a passage the reader picked (edited or focused), never the one playback made current.
        const item = reviewing() ? chosenPassage() : null;
        if (item) merge(item);
        return Boolean(item);
    },
    help() {
        if (!document.querySelector('[data-sp-review-keys]')) return false;
        toggleHelp();
        return true;
    },
    cancel() {
        return cancel();
    },
};

/** The plain keys (no Ctrl, not Esc) act only while the focus is in the transcript, its tools or the player. */
const PLAIN_KEYS = new Set(['play', 'prev', 'next', 'edit', 'help']);
const SCOPE = '[data-sp-transcript], [data-sp-player-bar], .sp-transcript-tools, .sp-transcript-player';

function onKey(event) {
    if (event.defaultPrevented) return;
    const action = shortcutFor(event, targetKind(event.target));
    if (!action) return;
    const target = event.target instanceof Element ? event.target : null;
    if (PLAIN_KEYS.has(action) && !(target && target.closest(SCOPE))) return;
    if (ACTIONS[action]()) event.preventDefault();
}

// ---------------------------------------------------------------------------
// Start
// ---------------------------------------------------------------------------

function initReview(config) {
    state.api = config.getAttribute('data-api') || '';
    try { state.i18n = JSON.parse(config.getAttribute('data-i18n') || '{}'); } catch (_e) { state.i18n = {}; }
    document.querySelectorAll('[data-sp-verify]').forEach((button) => {
        button.addEventListener('click', () => verify(button.getAttribute('data-sp-verify') === 'mark'));
    });
    if (!state.box || !state.box.hasAttribute('data-sp-review')) return;
    state.box.addEventListener('click', onToolClick);
    const toggle = document.querySelector('[data-sp-review-toggle]');
    if (toggle) toggle.addEventListener('click', () => setReviewing(!state.reviewing));
}

export function initTranscriptReview() {
    const box = document.querySelector('[data-sp-transcript]');
    state.player = initTranscriptPlayer(() => state.editor !== null);
    if (box) {
        state.box = box;
        state.list = box.querySelector('.sp-transcript-list');
    }
    const config = document.querySelector('[data-sp-review-config]');
    if (config) initReview(config);
    if (!box && !state.player) return;
    const keys = document.querySelector('[data-sp-review-keys-toggle]');
    if (keys) keys.addEventListener('click', () => toggleHelp());
    // The shortcut list opens in the flow above the transcript and stays open while the reader tries the
    // keys: its button, ? or Esc close it, not a click elsewhere (that would move the transcript under the pointer).
    document.addEventListener('click', (event) => {
        if (!event.target.closest('[data-sp-review-tools]')) closeMenus();
    });
    document.addEventListener('keydown', onKey);
    // A passage's review menu (tablet and mobile) closes when the focus leaves it.
    document.addEventListener('focusout', (event) => {
        const tools = event.target.closest && event.target.closest('[data-sp-review-tools]');
        if (tools && !tools.contains(event.relatedTarget)) closeMenus();
    });
    window.addEventListener('beforeunload', (event) => {
        if (state.editor && dirty(state.editor)) event.preventDefault();
    });
}
