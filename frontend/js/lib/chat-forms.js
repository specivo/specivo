/* What the dialogs about a chat's messages and requests share: sending to the REST API, saying what is wrong in
   the dialog, the assignee field (a picker, the chosen person, a button that clears them), and the subject that is
   offered for an issue only while the words of the message are copied (a meeting's transcript uses it too).
   Every text of the page or the server is set with textContent. */

import { apiErrorMessage } from './api-error';

/** *text* with its %(name)s filled from *values*. */
export function fillIn(text, values = {}) {
    return String(text || '').replace(/%\((\w+)\)s/g, (_m, name) => String(values[name] ?? ''));
}

export function readTexts(el) {
    try {
        return JSON.parse(el.getAttribute('data-i18n') || '{}');
    } catch (_e) {
        return {};
    }
}

/** {ok, status, data}; status 0: no answer. */
export async function send(method, url, body) {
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

/** What went wrong, for the reader; *texts* has "signedOut" and "failed". */
export function errorText(result, texts) {
    if (result.status === 401) return texts.signedOut;
    return result.data ? apiErrorMessage(result.data, texts.failed) : texts.failed;
}

/** The page at *url*, parsed; null when it is not the reader's any more (then *gone* is called) or did not come. */
export async function readPage(url, gone = null) {
    try {
        const response = await fetch(url, { credentials: 'same-origin' });
        if (response.status === 404 && gone) gone();
        if (!response.ok || response.redirected) return null;
        return new DOMParser().parseFromString(await response.text(), 'text/html');
    } catch (_e) {
        return null;
    }
}

/** Add the element *id* to what describes *field*, or take it away. */
function describe(field, id, add) {
    const ids = (field.getAttribute('aria-describedby') || '').split(' ').filter((one) => one && one !== id);
    if (add) ids.push(id);
    if (ids.length) field.setAttribute('aria-describedby', ids.join(' '));
    else field.removeAttribute('aria-describedby');
}

/** Say *message* in the dialog ('' clears it): under *field* when it is about one, else above the buttons. */
export function showError(dialog, message, field = null) {
    const lines = Array.from(dialog.querySelectorAll('[data-sp-chat-error], [data-sp-field-error]'));
    dialog.querySelectorAll('[aria-invalid="true"]').forEach((el) => {
        el.removeAttribute('aria-invalid');
        lines.forEach((line) => describe(el, line.id, false));
    });
    lines.forEach((line) => {
        line.textContent = '';
        line.hidden = true;
    });
    if (!message) return;
    const group = field && field.closest('.form-group');
    const out = (group && group.querySelector('[data-sp-field-error]')) || dialog.querySelector('[data-sp-chat-error]');
    out.textContent = message;
    out.hidden = false;
    if (!field) return;
    field.setAttribute('aria-invalid', 'true');
    describe(field, out.id, true);
    field.focus();
}

/** Choose *person* ({value, label}) in the dialog's assignee field; null: nobody. With *said* the reader did it. */
export function setAssignee(dialog, person, said = false) {
    const box = dialog.querySelector('[data-sp-chat-assignee]');
    if (!box) return;
    box.querySelector('input[name="assigned_to_id"]').value = person ? person.value : '';
    box.querySelector('[data-sp-chat-assignee-name]').textContent = person ? person.label : '';
    box.querySelector('[data-sp-chat-assignee-chosen]').hidden = !person;
    const current = box.querySelector('[data-sp-chat-assignee-current]');
    current.textContent = person ? fillIn(current.getAttribute('data-some'), { name: person.label }) : current.getAttribute('data-none');
    box.querySelector('[data-sp-chat-assignee-said]').textContent = said ? current.textContent : '';
    box.toggleAttribute('data-touched', said);
}

/** Whether the reader picked somebody, or cleared the field, since the dialog opened. */
export function assigneeTouched(dialog) {
    return dialog.querySelector('[data-sp-chat-assignee]').hasAttribute('data-touched');
}

export function initAssignee(dialog) {
    const clear = dialog.querySelector('[data-sp-chat-assignee-clear]');
    if (!clear) return;
    dialog.addEventListener('sp-chat-assignee-pick', (event) => setAssignee(dialog, event.detail, true));
    clear.addEventListener('click', () => {
        setAssignee(dialog, null, true);
        dialog.querySelector('[data-sp-chat-assignee] [role="combobox"]').focus();
    });
}

/* The subject of a new issue. Everybody who sees the issue reads it, so words of the message or
   the meeting are offered only while the box to copy them is ticked; what the reader typed is never touched. */

function followCopying(dialog) {
    const subject = dialog.querySelector('[name="subject"]');
    const copied = dialog.querySelector('[name="copy_quote"]').checked;
    if (copied && !subject.value.trim()) subject.value = dialog.spSubject;
    else if (!copied && subject.value === dialog.spSubject) subject.value = '';
}

/** Offer *subject* in the "Create issue" *dialog*, whose fields are as the page gave them. */
export function offerSubject(dialog, subject) {
    dialog.spSubject = subject;
    dialog.querySelector('[name="subject"]').value = '';
    followCopying(dialog);
}

/** The words of the open "Create issue" *dialog* are others now: offer *subject* instead, unless one was typed. */
export function offerSubjectAnew(dialog, subject) {
    const field = dialog.querySelector('[name="subject"]');
    if (field.value === dialog.spSubject) field.value = '';
    dialog.spSubject = subject;
    followCopying(dialog);
}

/** Put the part *selector* of *page* in its place in *dialog*. */
export function takeFrom(page, dialog, selector) {
    dialog.querySelector(selector).replaceWith(document.importNode(page.querySelector(selector), true));
}

/** The choice to copy the words, in the open *dialog*, as *page* gives it now. A box that is not ticked stays so: the
    reader may have said no. One that is ticked is not kept: the words, or who may read them, are others now. */
export function takeCopying(page, dialog) {
    const wanted = dialog.querySelector('[name="copy_quote"]').checked;
    takeFrom(page, dialog, '[data-sp-issue-copying]');
    if (!wanted) dialog.querySelector('[name="copy_quote"]').checked = false;
}

export function initSubject(dialog) {
    dialog.addEventListener('change', (event) => {
        if (event.target.name === 'copy_quote') followCopying(dialog);
    });
}

/** What the "Create issue" *form* asks for; {error, field} when something is missing (*texts* says it). */
export function issueBody(form, texts) {
    const subject = form.elements.namedItem('subject');
    if (!subject.value.trim()) return { error: texts.needText, field: subject };
    const body = {
        subject: subject.value.trim(),
        tracker_id: Number(form.elements.namedItem('tracker_id').value),
        copy_quote: form.elements.namedItem('copy_quote').checked,
    };
    const assignee = form.elements.namedItem('assigned_to_id').value;
    if (assignee) body.assigned_to_id = Number(assignee);
    return { body };
}

/** Let the keyboard scroll the quote of the open *dialog* when it is longer than its box. */
export function reachQuote(dialog) {
    const quote = dialog.querySelector('.sp-select-quote');
    if (!quote) return;
    if (quote.scrollHeight > quote.clientHeight) quote.tabIndex = 0;
    else quote.removeAttribute('tabindex');
}

/** *read* as a function that runs it one at a time: a call meanwhile runs it once more, with all that was asked. */
export function oneAtATime(read) {
    let running = false;
    let again = null;
    return async function run(detail = {}) {
        if (running) {
            again = { ...(again || {}), ...detail };
            return;
        }
        running = true;
        try {
            await read(detail);
        } finally {
            running = false;
        }
        if (!again) return;
        const next = again;
        again = null;
        await run(next);
    };
}
