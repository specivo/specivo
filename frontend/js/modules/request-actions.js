/* Actions on client requests, the same in the inbox and in a chat (pages/conversations/_request_macros.html).

   A button [data-sp-request-do] stands in the element of its request ([data-sp-request]). Reopening is sent at
   once; the other actions read their dialog from the server (_request_dialog.html), which is filled for the
   request as it is now, and send its form to the REST route, which checks every right again.

   When something was done, or the request turned out to have changed, the document gets "sp:request-changed" with
   {id, said, message}: request-inbox.js and chat-requests.js read their page anew and then say `said`. */

import {
    assigneeTouched, errorText, fillIn, initAssignee, initSubject, issueBody, offerSubject, offerSubjectAnew, reachQuote, readPage, readTexts, send, showError, takeCopying,
    takeFrom,
} from '../lib/chat-forms';
import { subjectFrom } from './transcript-select-rules';

const state = { box: null, texts: {}, busy: false, stale: false };

/** How long to wait for more live events before reading anew: of requests, and of anything else about a chat. */
const SOON = 400;
const LATER = 5000;

function t(key, values) {
    return fillIn(state.texts[key], values);
}

/** Say *message* in the page's line for requests. */
export function sayRequest(message, error = false) {
    const out = state.box && state.box.querySelector('[data-sp-request-status]');
    if (!out) return;
    out.classList.toggle('sp-review-message-error', error);
    out.textContent = '';
    if (message) requestAnimationFrame(() => { out.textContent = message; });
}

/** The page was read anew, or not (*fresh*): say what was done, or once that the page is out of date. */
export function sayRead(fresh, detail) {
    const told = state.stale;
    state.stale = !fresh;
    if (detail.said) sayRequest(detail.said, Boolean(detail.error));
    else if (!fresh && !told) sayRequest(t('loadFailed'), true);
    else if (fresh && told) sayRequest('');
}

/** This page itself is not the reader's any more: the server says so, instead of what was shown. */
export function leavePage() {
    window.location.reload();
}

export function requestText(key, values) {
    return t(key, values);
}

function changed(detail) {
    document.dispatchEvent(new CustomEvent('sp:request-changed', { detail }));
}

function required(form, name) {
    const field = form.elements.namedItem(name);
    return { field, value: field.value.trim() };
}

/** The request as the dialog shows it: the server refuses when it has changed since. */
function versionOf(dialog) {
    return Number(dialog.getAttribute('data-version'));
}

/** What each dialog sends: {method, body}, {error, field}, or {nothing}; `said` words the answer. */
const FORMS = {
    issue(form, dialog) {
        const asked = issueBody(form, state.texts);
        if (asked.error) return asked;
        // Only the messages shown here, as they read here, and only while the request has no others.
        const [numbers, versions] = ['data-numbers', 'data-versions'].map((name) => dialog.getAttribute(name).split(',').map(Number));
        const body = { ...asked.body, numbers, versions, lock_version: versionOf(dialog) };
        return { method: 'POST', body, said: (data) => t('issue', { ref: data.issue_ref }) };
    },
    link(form, dialog, submitter) {
        const target = required(form, 'target');
        const ref = submitter && submitter.name === 'suggested' ? submitter.value : target.value;
        if (!ref) return { error: t('needTarget'), field: target.field };
        // Only an issue settles a request.
        if (/^wiki:/i.test(ref)) return { error: t('needTarget'), field: target.field };
        return { method: 'POST', body: { target: ref, lock_version: versionOf(dialog) }, field: target.field, said: (data) => t('link', { ref: data.target_ref }) };
    },
    assign(form, dialog) {
        // The person may be one the reader is not shown, so what was not touched is not sent.
        if (!assigneeTouched(dialog)) return { nothing: true };
        const id = form.elements.namedItem('assigned_to_id').value;
        return {
            method: 'PATCH',
            body: { lock_version: versionOf(dialog), assignee_id: id ? Number(id) : null },
            said: (data) => (data.assignee ? t('assign', { name: data.assignee.name }) : t('unassign')),
        };
    },
    dismiss(form, dialog) {
        const reason = form.elements.namedItem('reason');
        const body = { lock_version: versionOf(dialog), reason: reason.value.trim() || null };
        return { method: 'POST', body, field: reason, said: () => t('dismiss') };
    },
};

const SHOWN = ['data-version', 'data-numbers', 'data-versions'];

/** The first words of the request in *dialog*. */
function firstWords(dialog) {
    const words = dialog.querySelector('[data-sp-request-words]');
    return words && words.firstChild ? words.firstChild.textContent : '';
}

/** Show the messages in the "Create issue" *dialog* as they are now, and keep what was typed; false when they are
    the same, or cannot be read. */
async function showAnew(dialog) {
    const page = await readPage(dialogUrl(dialog.spProject, dialog.spRequest, 'issue'));
    const fresh = page && page.querySelector('[data-sp-request-dialog]');
    if (!fresh || SHOWN.every((name) => fresh.getAttribute(name) === dialog.getAttribute(name))) return false;
    SHOWN.forEach((name) => dialog.setAttribute(name, fresh.getAttribute(name)));
    takeFrom(fresh, dialog, '.sp-select-source');
    takeCopying(fresh, dialog);
    offerSubjectAnew(dialog, subjectFrom(firstWords(dialog)));
    reachQuote(dialog);
    return true;
}

/** Why the server refused; an issue about words that changed is shown the new ones. */
async function refusalOf(dialog, result) {
    const issue = dialog.getAttribute('data-sp-request-dialog') === 'issue';
    // Closed while the new words were read: nobody sees them there, so the server's words say it.
    if (issue && result.status === 409 && dialog.open && await showAnew(dialog) && dialog.open) return t('reworded');
    return errorText(result, state.texts);
}

async function submit(dialog, submitter) {
    if (state.busy) return;
    const form = dialog.querySelector('form');
    const asked = FORMS[dialog.getAttribute('data-sp-request-dialog')](form, dialog, submitter);
    if (asked.error) {
        showError(dialog, asked.error, asked.field);
        return;
    }
    if (asked.nothing) {
        dialog.close();
        return;
    }
    state.busy = true;
    const buttons = Array.from(dialog.querySelectorAll('[type="submit"], [name="suggested"]'));
    buttons.forEach((button) => button.setAttribute('aria-disabled', 'true'));
    const result = await send(asked.method, dialog.getAttribute('data-url'), asked.body);
    const refusal = result.ok ? '' : await refusalOf(dialog, result);
    state.busy = false;
    buttons.forEach((button) => button.removeAttribute('aria-disabled'));
    if (!result.ok && !dialog.open) {
        // Closed meanwhile: the page says it, and shows the request as it is now.
        changed({ id: dialog.spRequest, said: refusal, error: true });
        return;
    }
    if (!result.ok) {
        showError(dialog, refusal, result.status === 422 || result.status === 404 ? asked.field : null);
        if (result.status === 409) dialog.spChanged = true; // the page shows an older state of the request
        return;
    }
    dialog.spOpener = null; // its row is drawn anew; the page decides where the focus goes
    dialog.spChanged = false;
    dialog.close();
    // Its message shows the issue it is linked to (conversation.js).
    const links = ['issue', 'link'].includes(dialog.getAttribute('data-sp-request-dialog'));
    const said = asked.said(result.data || {});
    changed({ id: dialog.spRequest, said, ...(links ? { message: Number(dialog.getAttribute('data-message')) } : {}) });
}

function dialogUrl(project, request, kind) {
    return window.spUrl(`/projects/${project}/conversation-requests/${request}/dialog/${kind}/`);
}

function show(dialog, project, request, opener) {
    document.body.append(dialog); // Alpine starts the pickers in it
    dialog.spProject = project;
    dialog.spRequest = request;
    if (dialog.querySelector('[name="subject"]')) offerSubject(dialog, subjectFrom(firstWords(dialog)));
    initSubject(dialog);
    initAssignee(dialog);
    dialog.querySelector('form').addEventListener('submit', (event) => {
        event.preventDefault();
        submit(dialog, event.submitter);
    });
    // Not submit buttons: Enter in the field below would press the first of them.
    dialog.querySelectorAll('[name="suggested"]').forEach((button) => {
        button.addEventListener('click', () => submit(dialog, button));
    });
    dialog.addEventListener('close', () => {
        // After modal.js gave the focus back.
        setTimeout(() => {
            dialog.remove();
            if (dialog.spChanged) changed({ id: request });
            document.dispatchEvent(new CustomEvent('sp:request-dialog-closed'));
        }, 0);
    });
    dialog.showModal();
    reachQuote(dialog);
    dialog.spOpener = opener;
    const first = dialog.querySelector('.sp-request-suggested button, form select, form input:not([type="hidden"])');
    if (first) first.focus();
}

async function open(kind, row, button) {
    if (state.busy) return;
    state.busy = true;
    button.setAttribute('aria-busy', 'true');
    const id = row.getAttribute('data-sp-request');
    const project = row.getAttribute('data-project');
    let result = null;
    if (kind === 'reopen') {
        result = await send('POST', window.spUrl(`/api/v1/projects/${project}/conversation-requests/${id}/reopen/`), {
            lock_version: Number(row.getAttribute('data-version')),
        });
    } else {
        const page = await readPage(dialogUrl(project, id, kind));
        const dialog = page && page.querySelector('[data-sp-request-dialog]');
        if (dialog) show(document.importNode(dialog, true), project, id, button);
        else result = { ok: false, status: 0, data: null };
    }
    state.busy = false;
    button.removeAttribute('aria-busy');
    if (!result) return;
    // The request changed meanwhile, or is not the reader's any more: the page is read anew and shows it.
    if (result.ok) changed({ id, said: t('reopen') });
    else changed({ id, said: errorText(result, state.texts), error: true });
}

export function requestDialogOpen() {
    return Boolean(document.querySelector('[data-sp-request-dialog][open]'));
}

/** Call *refresh* when a request may have changed: here, or anywhere (`about(payload)` picks the live events).

    Other changes of a chat matter too: hidden words, a speaker's name, who may open it. A new message is one of
    them, so those are read in a while and together. */
export function onRequestChange(refresh, about) {
    let timer = 0;
    let due = 0;
    let waits = false;
    const later = (wait) => {
        const at = Date.now() + wait;
        if (timer && due <= at) return;
        clearTimeout(timer);
        due = at;
        timer = setTimeout(() => {
            timer = 0;
            // A dialog gives the focus back to its button, so the button has to stay until it closes.
            if (requestDialogOpen()) waits = true;
            else refresh({});
        }, wait);
    };
    document.addEventListener('sp:request-changed', (event) => {
        clearTimeout(timer);
        timer = 0;
        waits = false;
        refresh(event.detail);
    });
    document.addEventListener('sp:request-dialog-closed', () => {
        if (waits) later(SOON);
        waits = false;
    });
    const live = window.spRealtime;
    if (!live) return;
    live.onUser('conversation.updated', (event) => {
        const payload = event.payload || event;
        if (about(payload)) later((payload.changed || []).includes('requests') ? SOON : LATER);
    });
    live.onResync(() => later(SOON));
    live.onPoll(() => later(SOON));
}

export function initRequestActions() {
    state.box = document.querySelector('[data-sp-requests]');
    if (!state.box) return;
    state.texts = readTexts(state.box);
    document.addEventListener('click', (event) => {
        const button = event.target.closest('[data-sp-request-do]');
        if (button) open(button.getAttribute('data-sp-request-do'), button.closest('[data-sp-request]'), button);
    });
}
