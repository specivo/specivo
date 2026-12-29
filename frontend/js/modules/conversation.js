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

import { apiErrorMessage } from '../lib/api-error';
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
    /** Request ids by message: an issue that failed is tried again on the same request. */
    requests: new Map(),
};

function t(key, values = {}) {
    return String(state.i18n[key] || '').replace(/%\((\w+)\)s/g, (_m, name) => String(values[name] ?? ''));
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

// ---------------------------------------------------------------------------
// Requests
// ---------------------------------------------------------------------------

async function send(method, url, body) {
    const options = { method, credentials: 'same-origin', headers: { Accept: 'application/json' } };
    if (body !== undefined) {
        options.headers['Content-Type'] = 'application/json';
        options.body = JSON.stringify(body);
    }
    try {
        const response = await window.spFetch(url, options);
        const json = (response.headers.get('content-type') || '').includes('json');
        return { ok: response.ok, status: response.status, data: json ? await response.json() : null };
    } catch (_e) {
        return { ok: false, status: 0, data: null };
    }
}

function errorOf(result) {
    if (result.status === 401) return t('signedOut');
    return result.data ? apiErrorMessage(result.data, t('failed')) : t('failed');
}

function api(path) {
    return state.box.getAttribute('data-api') + path;
}

/** Draw message *number* anew, keeping whether its speaker is named; the focus goes to it. */
async function redraw(number) {
    // Those that answer the message quote it, so they are read anew with it.
    const answers = Array.from(state.list.querySelectorAll(`[data-sp-chat-reply-to="${number}"]`),
        (reply) => numberOf(reply.closest(MESSAGE)));
    const numbers = Array.from(new Set([number, ...answers]));
    if (!document.getElementById(`p${number}`)) return;
    let html = '';
    try {
        const asked = new URLSearchParams({ numbers: numbers.join(',') });
        const shown = new URLSearchParams(window.location.search); // a thread or a search says more of a message
        ['thread', 'q'].forEach((name) => { if (shown.get(name)) asked.set(name, shown.get(name)); });
        const response = await fetch(`${state.box.getAttribute('data-messages')}?${asked}`, {
            credentials: 'same-origin', headers: { 'HX-Request': 'true' },
        });
        if (response.ok && !response.redirected) html = await response.text();
    } catch (_e) { /* the page is loaded again below */ }
    const page = new DOMParser().parseFromString(html, 'text/html');
    if (!numbers.every((one) => page.getElementById(`p${one}`))) {
        window.location.reload(); // also when more messages answer it than one request may ask for
        return;
    }
    numbers.forEach((one) => replaceMessage(document.getElementById(`p${one}`), page.getElementById(`p${one}`)));
    document.querySelector(`#p${number} [data-sp-chat-menu-toggle]`).focus({ preventScroll: true });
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

/** Add the element *id* to what describes *field*, or take it away. */
function describe(field, id, add) {
    const ids = (field.getAttribute('aria-describedby') || '').split(' ').filter((one) => one && one !== id);
    if (add) ids.push(id);
    if (ids.length) field.setAttribute('aria-describedby', ids.join(' '));
    else field.removeAttribute('aria-describedby');
}

function showError(dialog, message, field = null) {
    const out = dialog.querySelector('[data-sp-chat-error]');
    dialog.querySelectorAll('[aria-invalid="true"]').forEach((el) => {
        el.removeAttribute('aria-invalid');
        describe(el, out.id, false);
    });
    out.textContent = message || '';
    out.hidden = !message;
    if (!field) return;
    field.setAttribute('aria-invalid', 'true');
    describe(field, out.id, true);
    field.focus();
}

function setAssignee(dialog, user) {
    const box = dialog.querySelector('[data-sp-chat-assignee]');
    if (!box) return;
    box.querySelector('input[name="assigned_to_id"]').value = user ? user.value : '';
    box.querySelector('[data-sp-chat-assignee-name]').textContent = user ? user.label : '';
    box.querySelector('[data-sp-chat-assignee-chosen]').hidden = !user;
}

function openDialog(kind, item, opener) {
    const dialog = state.box.querySelector(`[data-sp-chat-dialog="${kind}"]`);
    const words = textOf(item);
    dialog.querySelector('form').reset();
    dialog.spMessage = numberOf(item);
    dialog.querySelectorAll('[data-sp-chat-number]').forEach((el) => { el.textContent = `#${numberOf(item)}`; });
    const quote = dialog.querySelector('[data-sp-chat-quote]');
    if (quote) {
        quote.textContent = words;
        dialog.querySelector('[data-sp-chat-quote-file]').hidden = !item.hasAttribute('data-from-file');
    }
    if (kind === 'redact') dialog.querySelector('textarea').value = words;
    if (kind === 'issue') {
        const copying = dialog.querySelector('[name="copy_quote"]');
        dialog.querySelector('[name="subject"]').value = copying.disabled ? '' : subjectFrom(words);
        setAssignee(dialog, null);
    }
    showError(dialog, '');
    dialog.showModal();
    dialog.spOpener = opener;
    const first = dialog.querySelector('form input:not([type="hidden"]), form select, form textarea');
    if (first) first.focus();
}

/** The request of message *number*: the open one it has, or a new one. */
async function requestOf(number) {
    if (state.requests.has(number)) return { ok: true, id: state.requests.get(number) };
    const result = await send('POST', api(`passages/${number}/request/`));
    if (result.ok) state.requests.set(number, result.data.id);
    return { ...result, id: result.ok ? result.data.id : 0 };
}

const SUBMIT = {
    async link(form, number) {
        const field = form.elements.namedItem('target');
        const target = field.value.trim();
        if (!target) return { error: t('needTarget'), field };
        const result = await send('POST', api(`passages/${number}/links/`), { target });
        return result.ok ? { said: t('linked', { ref: result.data.target_ref }) } : { error: errorOf(result), field };
    },
    async issue(form, number) {
        const field = form.elements.namedItem('subject');
        const subject = field.value.trim();
        if (!subject) return { error: t('needText'), field };
        const request = await requestOf(number);
        if (!request.ok) return { error: errorOf(request) };
        const body = {
            subject,
            tracker_id: Number(form.elements.namedItem('tracker_id').value),
            copy_quote: form.elements.namedItem('copy_quote').checked,
        };
        const assignee = form.elements.namedItem('assigned_to_id').value;
        if (assignee) body.assigned_to_id = Number(assignee);
        const result = await send('POST', `${state.box.getAttribute('data-requests')}${request.id}/issue/`, body);
        if (!result.ok) return { error: errorOf(result) };
        state.requests.delete(number);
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
    const submit = dialog.querySelector('[type="submit"]');
    submit.setAttribute('aria-disabled', 'true');
    try {
        const done = await SUBMIT[dialog.getAttribute('data-sp-chat-dialog')](dialog.querySelector('form'), dialog.spMessage);
        if (done.error) {
            showError(dialog, done.error, done.field);
            return;
        }
        dialog.spOpener = null; // its message is drawn anew and takes the focus
        dialog.close();
        await redraw(dialog.spMessage);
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
        say(result.ok ? t('marked') : errorOf(result), !result.ok);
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

function initDialogs() {
    state.box.querySelectorAll('[data-sp-chat-dialog]').forEach((dialog) => {
        dialog.querySelector('form').addEventListener('submit', (event) => {
            event.preventDefault();
            submitDialog(dialog);
        });
        dialog.addEventListener('sp-chat-assignee-pick', (event) => setAssignee(dialog, event.detail));
        const clear = dialog.querySelector('[data-sp-chat-assignee-clear]');
        if (clear) clear.addEventListener('click', () => {
            setAssignee(dialog, null);
            document.getElementById('sp-chat-issue-assignee').focus();
        });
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
}
