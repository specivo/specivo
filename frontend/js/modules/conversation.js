/* A project's chats: the page of one chat, and the "Connect a chat" dialog of the list.

   Messages (pages/conversations/_chat.html). The region holds one window of messages; the links "Older messages"
   and "Newer messages" at its ends are pages of their own, and htmx puts their messages in their place once they
   scroll into view. Here: the reader stays at the message they were reading, a day named on both sides of the
   seam is named once, and the focus of a pressed link goes to a message. An address "#p34" whose message is not
   in the window opens the window around it ("?at=34#p34").

   One menu serves every message. Its button puts it under the message, in the flow; the arrow keys, Home and End
   move in it, Escape closes it and gives the focus back. Its actions call the REST routes, which check every
   right again; then the message is drawn anew from the server. After hiding or deleting, the issues that still
   hold a copy of the words are listed above the messages. Every text of the page or the server is set with
   textContent.

   Saying who a person is (_person.html, htmx) relabels their messages: the answer's sp:chat-speaker event. */

import {
    errorText, fillIn, initAssignee, initSubject, issueBody, offerSubject, offerSubjectAnew, reachQuote, readPage, send,
    setAssignee, showError, takeCopying, takeFrom,
} from '../lib/chat-forms';
import { announce, writeClipboard } from '../lib/clipboard';
import { codeLength, codePointsBefore, subjectFrom } from './transcript-select-rules';

const MESSAGE = '.sp-chat-message';

const state = {
    box: null,
    list: null,
    scroll: null,
    menu: null,
    menuHome: null,
    menuButton: null,
    i18n: {},
    busy: false,
};

function t(key, values = {}) {
    return fillIn(state.i18n[key], values);
}

function errorOf(result) {
    return errorText(result, state.i18n);
}

function say(message, error = false) {
    const out = state.box.querySelector('[data-sp-chat-status]');
    out.classList.toggle('sp-review-message-error', error);
    out.textContent = '';
    if (message) requestAnimationFrame(() => { out.textContent = message; });
}

function numberOf(item) {
    return Number(item.getAttribute('data-message'));
}

function textOf(item) {
    const text = item.querySelector('[data-sp-chat-text]');
    return text ? text.textContent : '';
}

// ---------------------------------------------------------------------------
// Windows
// ---------------------------------------------------------------------------

/** The first message that is in view, and where: what must not move when messages come in. */
function anchorInView() {
    const top = state.scroll.getBoundingClientRect().top;
    const item = Array.from(state.list.querySelectorAll(MESSAGE)).find((el) => el.getBoundingClientRect().bottom > top);
    return item ? { item, top: item.getBoundingClientRect().top } : null;
}

function nameDaysOnce() {
    const seen = new Set();
    state.list.querySelectorAll('[data-day]').forEach((day) => {
        const key = day.getAttribute('data-day');
        if (seen.has(key)) day.remove();
        seen.add(key);
    });
}

/** The message nearest to the link *more*: where the reader goes on after the link gave way to its messages. */
function messageBeside(more, direction) {
    let item = more;
    do {
        item = direction === 'older' ? item.nextElementSibling : item.previousElementSibling;
    } while (item && !item.matches(MESSAGE));
    return item;
}

function initWindows() {
    let anchor = null;
    let focusOn = null;
    let direction = null;
    let pressed = false;
    // Moving the focus to the link scrolls it into view: that alone loads nothing, a press does.
    state.list.addEventListener('htmx:beforeRequest', (event) => {
        const more = event.target.closest('[data-sp-chat-more]');
        if (!more) return;
        const cause = event.detail.requestConfig && event.detail.requestConfig.triggeringEvent;
        pressed = Boolean(cause && cause.type === 'click');
        if (!pressed && more.contains(document.activeElement)) event.preventDefault();
    });
    state.list.addEventListener('htmx:beforeSwap', (event) => {
        const more = event.target.closest('[data-sp-chat-more]');
        const xhr = event.detail.xhr;
        if (!more) return;
        // Signed out, or gone: the page of the link says so, not a fragment inside the list.
        if (xhr.status >= 400 || !/data-message=|data-sp-chat-end/.test(xhr.responseText)) {
            event.detail.shouldSwap = false;
            say(t('loadFailed'), true);
            return;
        }
        anchor = anchorInView();
        direction = more.getAttribute('data-sp-chat-more');
        focusOn = more.contains(document.activeElement) ? messageBeside(more, direction) : null;
    });
    state.list.addEventListener('htmx:afterSwap', () => {
        if (!direction) return; // told once for every element that came in
        nameDaysOnce();
        if (anchor && anchor.item.isConnected) {
            state.scroll.scrollTop += anchor.item.getBoundingClientRect().top - anchor.top;
        }
        if (focusOn) focusOn.focus({ preventScroll: true });
        if (pressed) say(t(direction === 'older' ? 'olderLoaded' : 'newerLoaded'));
        anchor = null;
        focusOn = null;
        direction = null;
    });
    // A request that never got an answer leaves its link, which works as a page.
    state.list.addEventListener('htmx:sendError', () => say(t('loadFailed'), true));
}

/** Open the window around the message the address names when it is not on the page. */
function followHash() {
    const match = /^#p(\d{1,10})$/.exec(window.location.hash);
    if (!match || document.getElementById(`p${match[1]}`)) return;
    const url = new URL(state.box.getAttribute('data-page'), window.location.origin);
    if (new URLSearchParams(window.location.search).get('at') === match[1]) return;
    url.searchParams.set('at', match[1]);
    url.hash = window.location.hash;
    window.location.replace(url.toString());
}

function initHash() {
    followHash();
    window.addEventListener('hashchange', followHash);
    // A link to a message that is here already needs no new page.
    state.list.addEventListener('click', (event) => {
        const link = event.target.closest('a.sp-chat-reply, a.sp-transcript-time');
        if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        const target = document.getElementById(new URL(link.href).hash.slice(1));
        if (!target) return;
        event.preventDefault();
        window.location.hash = target.id;
        target.focus();
    });
}

// ---------------------------------------------------------------------------
// The menu
// ---------------------------------------------------------------------------

function menuItems() {
    return Array.from(state.menu.querySelectorAll('[data-sp-chat-do]')).filter((el) => !el.hidden);
}

function closeMenu(focusButton = false) {
    if (state.menu.hidden) return;
    const button = state.menuButton;
    state.menu.hidden = true;
    state.menuHome.append(state.menu);
    state.menuButton = null;
    if (!button) return;
    button.setAttribute('aria-expanded', 'false');
    if (focusButton && button.isConnected) button.focus();
}

function openMenu(button) {
    const again = state.menuButton === button;
    closeMenu(again);
    if (again) return;
    const item = button.closest(MESSAGE);
    const gone = item.hasAttribute('data-hidden');
    state.menu.querySelectorAll('[data-sp-chat-live]').forEach((el) => { el.hidden = gone; });
    state.menu.querySelectorAll('[data-sp-chat-undeleted]').forEach((el) => { el.hidden = item.hasAttribute('data-deleted'); });
    const history = state.menu.querySelector('[data-sp-chat-do="history"]');
    history.href = `${state.box.getAttribute('data-page')}?tab=history&message=${numberOf(item)}`;
    item.append(state.menu);
    state.menu.hidden = false;
    state.menuButton = button;
    button.setAttribute('aria-expanded', 'true');
    state.menu.scrollIntoView({ block: 'nearest' });
    menuItems()[0].focus({ preventScroll: true });
}

function onMenuKey(event) {
    if (event.key === 'Escape') {
        event.preventDefault();
        closeMenu(true);
        return;
    }
    const items = menuItems();
    const at = items.indexOf(document.activeElement);
    const steps = {
        ArrowDown: at + 1, ArrowRight: at + 1, ArrowUp: at - 1, ArrowLeft: at - 1, Home: 0, End: items.length - 1,
    };
    if (at < 0 || steps[event.key] === undefined) return;
    event.preventDefault();
    items[(steps[event.key] + items.length) % items.length].focus();
}

function api(path) {
    return state.box.getAttribute('data-api') + path;
}

/** Draw message *number* anew, keeping whether its speaker is named; the focus goes to it. False when it cannot be
    read, also when more messages answer it than one request may ask for. */
async function drawAnew(number) {
    // Those that answer the message quote it, so they are read anew with it.
    const answers = Array.from(state.list.querySelectorAll(`[data-sp-chat-reply-to="${number}"]`),
        (reply) => numberOf(reply.closest(MESSAGE)));
    const numbers = Array.from(new Set([number, ...answers]));
    let html = '';
    try {
        const asked = new URLSearchParams({ numbers: numbers.join(',') });
        const shown = new URLSearchParams(window.location.search); // a thread or a search says more of a message
        ['thread', 'q'].forEach((name) => { if (shown.get(name)) asked.set(name, shown.get(name)); });
        const response = await fetch(`${state.box.getAttribute('data-messages')}?${asked}`, {
            credentials: 'same-origin', headers: { 'HX-Request': 'true' },
        });
        if (response.ok && !response.redirected) html = await response.text();
    } catch (_e) { /* the caller decides what now */ }
    const page = new DOMParser().parseFromString(html, 'text/html');
    if (!numbers.every((one) => page.getElementById(`p${one}`))) return false;
    numbers.forEach((one) => replaceMessage(document.getElementById(`p${one}`), page.getElementById(`p${one}`)));
    document.querySelector(`#p${number} [data-sp-chat-menu-toggle]`).focus({ preventScroll: true });
    return true;
}

/** Draw message *number* anew if it is on the page, or else the whole page. */
async function redraw(number) {
    if (document.getElementById(`p${number}`) && !await drawAnew(number)) window.location.reload();
}

/** Put *fresh* in the place of *old*, which keeps whether it starts a turn. */
function replaceMessage(old, fresh) {
    const turn = old.classList.contains('sp-transcript-turn');
    fresh.classList.toggle('sp-transcript-turn', turn);
    fresh.querySelector('[data-sp-speaker-name]').classList.toggle('sp-visually-hidden', !turn);
    old.replaceWith(document.importNode(fresh, true));
}

/** The issues that hold a copy of what was hidden: the note the page shows managers, read anew. */
async function showCopies(copies) {
    if (!copies || !(copies.issues.length || copies.hidden_count)) return false;
    try {
        const response = await fetch(state.box.getAttribute('data-page'), { credentials: 'same-origin' });
        if (!response.ok || response.redirected) return false;
        const page = new DOMParser().parseFromString(await response.text(), 'text/html');
        const note = page.querySelector('[data-sp-chat-copies]');
        const here = state.box.querySelector('[data-sp-chat-copies]');
        here.replaceChildren(...Array.from(note.childNodes, (node) => document.importNode(node, true)));
        here.focus();
        return true;
    } catch (_e) {
        return false;
    }
}

// ---------------------------------------------------------------------------
// Actions and their dialogs
// ---------------------------------------------------------------------------

/** Put into *dialog* whether an issue copies the words, as the chat is now, with *take*; false when that cannot be
    read. */
async function readCopying(dialog, take) {
    const page = await readPage(state.box.getAttribute('data-issue-copying'));
    if (!page || !page.querySelector('[data-sp-issue-copying]')) return false;
    take(page, dialog);
    return true;
}

/** Show in *dialog* what message *item* says on the page, and remember which version of it that is. */
function quoteMessage(dialog, item) {
    dialog.spVersion = Number(item.getAttribute('data-lock'));
    const quote = dialog.querySelector('[data-sp-chat-quote]');
    if (quote) quote.textContent = textOf(item);
    dialog.querySelector('[data-sp-chat-quote-file]').hidden = !item.hasAttribute('data-from-file');
}

/** The message in the "Create issue" *dialog* as it is now, there and on the page, and what was typed is kept;
    false when it is the same, or gone, or cannot be read (loading the page again would lose what was typed). */
async function quoteAnew(dialog) {
    if (!await drawAnew(dialog.spMessage)) return false;
    const item = document.getElementById(`p${dialog.spMessage}`);
    dialog.spOpener = item.querySelector('[data-sp-chat-menu-toggle]');
    if (item.hasAttribute('data-deleted') || Number(item.getAttribute('data-lock')) === dialog.spVersion) return false;
    if (!await readCopying(dialog, takeCopying)) return false;
    quoteMessage(dialog, item);
    offerSubjectAnew(dialog, subjectFrom(textOf(item)));
    reachQuote(dialog);
    return true;
}

function openDialog(kind, item, opener) {
    const dialog = state.box.querySelector(`[data-sp-chat-dialog="${kind}"]`);
    const words = textOf(item);
    dialog.querySelector('form').reset();
    dialog.spMessage = numberOf(item);
    dialog.querySelectorAll('[data-sp-chat-number]').forEach((el) => { el.textContent = `#${numberOf(item)}`; });
    quoteMessage(dialog, item);
    if (kind === 'redact') dialog.querySelector('textarea').value = words;
    if (kind === 'issue') {
        offerSubject(dialog, subjectFrom(words));
        setAssignee(dialog, null);
    }
    showError(dialog, '');
    dialog.showModal();
    reachQuote(dialog);
    dialog.spOpener = opener;
    const first = dialog.querySelector('form input:not([type="hidden"]), form select, form textarea');
    if (first) first.focus();
}

/** The request of message *number*: the open one it has, so also after an issue that failed, or a new one. With
    *version* only while the message is at it, so that a refused issue leaves no new request behind. */
async function requestOf(number, version) {
    const result = await send('POST', api(`passages/${number}/request/`), version === undefined ? undefined : { lock_version: version });
    return { ...result, id: result.ok ? result.data.id : 0 };
}

/** Why there is no issue; when the words changed, the open *dialog* shows the new ones. */
async function issueRefused(dialog, result) {
    const anew = result.status === 409 && dialog.open && await quoteAnew(dialog);
    // Closed while the new words were read: nobody sees them there, so the server's words say it.
    return { error: anew && dialog.open ? t('reworded') : errorOf(result) };
}

const SUBMIT = {
    async link(form, number) {
        const field = form.elements.namedItem('target');
        const target = field.value.trim();
        if (!target) return { error: t('needTarget'), field };
        const result = await send('POST', api(`passages/${number}/links/`), { target });
        return result.ok ? { said: t('linked', { ref: result.data.target_ref }) } : { error: errorOf(result), field };
    },
    async issue(form, number, dialog) {
        const version = dialog.spVersion;
        const asked = issueBody(form, state.i18n); // all of it now: the form is another message's once this one is closed
        if (asked.error) return asked;
        const request = await requestOf(number, version);
        if (!request.ok) return issueRefused(dialog, request);
        // The request can hold more messages than the one that was shown.
        const body = { ...asked.body, numbers: [number], versions: [version] };
        const result = await send('POST', `${state.box.getAttribute('data-requests')}${request.id}/issue/`, body);
        if (!result.ok) return issueRefused(dialog, result);
        return { said: t('issueCreated', { ref: result.data.issue_ref }) };
    },
    async redact(form, number) {
        const text = form.elements.namedItem('text');
        const body = {};
        if (form.elements.namedItem('what').value === 'part') {
            if (text.selectionEnd <= text.selectionStart) return { error: t('needWords'), field: text };
            body.start = codePointsBefore(text.value, text.selectionStart);
            body.end = codePointsBefore(text.value, text.selectionEnd);
            body.lock_version = Number(document.getElementById(`p${number}`).getAttribute('data-lock'));
        }
        const result = await send('POST', api(`passages/${number}/redact/`), body);
        return result.ok ? { said: t('redacted'), copies: result.data.quote_copies } : { error: errorOf(result) };
    },
    async delete(_form, number) {
        const result = await send('DELETE', api(`passages/${number}/`));
        return result.ok ? { said: t('deleted'), copies: result.data.quote_copies } : { error: errorOf(result) };
    },
};

async function submitDialog(dialog) {
    if (state.busy) return;
    state.busy = true;
    const number = dialog.spMessage;
    const submit = dialog.querySelector('[type="submit"]');
    submit.setAttribute('aria-disabled', 'true');
    try {
        const done = await SUBMIT[dialog.getAttribute('data-sp-chat-dialog')](dialog.querySelector('form'), number, dialog);
        if (done.error) {
            if (dialog.open) showError(dialog, done.error, done.field);
            else say(done.error, true); // closed meanwhile: nobody would read it there
            return;
        }
        dialog.spOpener = null; // its message is drawn anew and takes the focus
        dialog.close();
        await redraw(number);
        document.dispatchEvent(new CustomEvent('sp:request-changed', { detail: {} }));
        await showCopies(done.copies);
        say(done.said);
    } finally {
        state.busy = false;
        submit.removeAttribute('aria-disabled');
    }
}

async function act(kind, item) {
    const button = state.menuButton;
    closeMenu(true);
    if (kind === 'copy') {
        const url = new URL(item.getAttribute('data-url'), window.location.origin).toString();
        const copied = await writeClipboard(url);
        say(t(copied ? 'copied' : 'copyFailed'), !copied);
    } else if (kind === 'request') {
        const result = await requestOf(numberOf(item));
        if (result.ok) document.dispatchEvent(new CustomEvent('sp:request-changed', { detail: {} }));
        say(result.ok ? t('marked') : errorOf(result), !result.ok);
    } else if (state.busy) {
        say(t('sending'), true); // its answer belongs to the dialog that was closed
    } else if (kind === 'issue') {
        state.busy = true;
        button.setAttribute('aria-busy', 'true');
        const read = await readCopying(state.box.querySelector('[data-sp-chat-dialog="issue"]'),
            (page, dialog) => takeFrom(page, dialog, '[data-sp-issue-copying]'));
        state.busy = false;
        button.removeAttribute('aria-busy');
        if (read) openDialog(kind, item, button);
        else say(t('failed'), true);
    } else {
        openDialog(kind, item, button);
    }
}

function initMenu() {
    state.box.addEventListener('click', (event) => {
        const toggle = event.target.closest('[data-sp-chat-menu-toggle]');
        if (toggle) {
            openMenu(toggle);
            return;
        }
        const action = event.target.closest('[data-sp-chat-do]');
        if (!action || action.getAttribute('data-sp-chat-do') === 'history') return;
        act(action.getAttribute('data-sp-chat-do'), action.closest(MESSAGE));
    });
    state.menu.addEventListener('keydown', onMenuKey);
}

/** A request was linked to an issue by its mark, not by the menu: its message shows that. */
function initLinkedRequests() {
    document.addEventListener('sp:request-changed', (event) => {
        if (event.detail.message) redraw(event.detail.message);
    });
}

function initDialogs() {
    state.box.querySelectorAll('[data-sp-chat-dialog]').forEach((dialog) => {
        dialog.querySelector('form').addEventListener('submit', (event) => {
            event.preventDefault();
            submitDialog(dialog);
        });
        initAssignee(dialog);
        initSubject(dialog);
    });
    const text = document.getElementById('sp-chat-redact-text');
    if (!text) return;
    const picked = text.closest('form').querySelector('[data-sp-chat-picked]');
    const hint = picked.textContent;
    text.addEventListener('select', () => {
        const words = text.value.slice(text.selectionStart, text.selectionEnd);
        if (words) text.form.elements.namedItem('what').value = 'part';
        picked.textContent = codeLength(words) ? picked.getAttribute('data-label').replace('%(words)s', words) : hint;
    });
    text.form.addEventListener('reset', () => { picked.textContent = hint; });
}

/** Somebody said who a speaker is: their messages on the page get the name. */
function initSpeakers() {
    document.body.addEventListener('sp:chat-speaker', (event) => {
        const { id, name } = event.detail;
        document.querySelectorAll(`${MESSAGE}[data-speaker-id="${Number(id)}"] [data-sp-speaker-name]`).forEach((el) => {
            el.textContent = name;
        });
        document.querySelectorAll(`[data-sp-reply-speaker="${Number(id)}"] .sp-chat-reply-who`).forEach((el) => {
            el.textContent = t('replyTo', { name });
        });
        const row = document.getElementById(`sp-chat-person-${Number(id)}`);
        if (row) requestAnimationFrame(() => (document.getElementById(row.id) || row).focus({ preventScroll: true }));
    });
}

/** The htmx forms (a person, a connect code): what no answer of the server says is said beside the form. */
function initFailures() {
    const FORMS = '.sp-chat-person, [data-sp-connect]';
    const fail = (el) => {
        const out = el.querySelector('[data-sp-chat-failed]');
        if (!out) return;
        out.textContent = out.getAttribute('data-message');
        out.hidden = false;
    };
    const failed = (event) => {
        const box = event.target.closest(FORMS);
        // The line that waits for the chat asks again by itself.
        if (box && !event.target.closest('[data-sp-connect-result]')) fail(box);
    };
    document.body.addEventListener('htmx:responseError', failed);
    document.body.addEventListener('htmx:sendError', failed);
    document.body.addEventListener('htmx:beforeSwap', (event) => {
        const box = event.target.closest(FORMS);
        if (!box || !/<html/i.test(event.detail.xhr.responseText)) return;
        event.detail.shouldSwap = false; // the sign-in page of a session that ended
        const result = box.querySelector('[data-sp-connect-result]');
        if (result) result.dispatchEvent(new CustomEvent('sp:chat-connect-again'));
        fail(box);
    });
    document.body.addEventListener('htmx:afterSwap', (event) => {
        const row = event.target.closest('.sp-chat-person[aria-describedby]');
        if (row) row.focus();
    });
}

// ---------------------------------------------------------------------------
// Codes: connecting a chat, linking an account
// ---------------------------------------------------------------------------

function initCodes() {
    document.addEventListener('click', async (event) => {
        const copy = event.target.closest('[data-sp-chat-copy]');
        if (!copy) return;
        const copied = await writeClipboard(copy.getAttribute('data-sp-chat-copy'));
        const status = copy.closest('.sp-import-body, .sp-connected').querySelector('[data-sp-chat-copy-status]');
        status.classList.remove('sp-visually-hidden');
        announce(status, copy.getAttribute(copied ? 'data-copied' : 'data-failed'));
    });
}

function initConnect() {
    const dialog = document.querySelector('[data-sp-connect]');
    const form = dialog && dialog.querySelector('[data-sp-connect-form]');
    if (!form) return;
    const result = dialog.querySelector('[data-sp-connect-result]');
    const again = () => {
        result.replaceChildren(); // also ends the waiting line's requests
        form.hidden = false;
    };
    result.addEventListener('htmx:afterSwap', () => {
        form.hidden = true;
        const focus = result.querySelector('[data-sp-connect-focus]');
        if (focus) focus.focus();
    });
    result.addEventListener('click', (event) => {
        if (!event.target.closest('[data-sp-connect-again]')) return;
        again();
        form.querySelector('input[name="access"]:checked').focus();
    });
    result.addEventListener('sp:chat-connect-again', again);
    dialog.addEventListener('close', () => {
        again();
        form.querySelector('[data-sp-chat-failed]').hidden = true;
    });
}

export function initConversation() {
    initCodes();
    initConnect();
    initSpeakers();
    initFailures();
    state.box = document.querySelector('[data-sp-chat]');
    if (!state.box) return;
    try {
        state.i18n = JSON.parse(state.box.getAttribute('data-i18n') || '{}');
    } catch (_e) {
        state.i18n = {};
    }
    state.menu = state.box.querySelector('[data-sp-chat-menu]');
    state.menuHome = state.box.querySelector('[data-sp-chat-menu-home]');
    state.list = state.box.querySelector('[data-sp-chat-list]');
    state.scroll = document.getElementById('sp-chat-scroll');
    if (!state.list) return;
    initWindows();
    initHash();
    initMenu();
    initDialogs();
    initLinkedRequests();
}
