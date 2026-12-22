/* Meeting page, History tab: "Undo redaction" and "Purge text permanently" on a redaction's row.

   Undo is offered to signed-in instance administrators, purge to signed-in global and project
   administrators. The row's buttons ([data-sp-redaction="<redaction id>"]) open their confirm dialog
   ([data-sp-redaction-dialog="undo" | "purge"], pages/meetings/_history.html) through modal.js, which
   keeps the focus in it, closes it on Escape and gives the focus back to the button. The dialog names
   the redaction it acts on (the button's data-sp-redaction-target). Confirming sends
   POST {api}redactions/{id}/{undo|purge}/ with {"confirm": true}. While it runs the dialog cannot be
   closed, the buttons are aria-disabled (they keep the focus) and a status line says so. On success
   the page opens the History tab again with the dialog's notice (data-notice; "undone_unplaced",
   "undone_hidden" or "undone_purged" when an undo could not put the words back into the passage) and the focus on the redaction's row
   (#history-redaction-<id>); a refusal stays in the dialog, in its alert line, and the focus goes
   back to the confirm button. The REST routes check who may act themselves; texts are set with
   textContent. */

import { apiErrorMessage } from '../lib/api-error';

const ROW_PREFIX = 'history-redaction-';
const ACTIONS = new Set(['undo', 'purge']);

function messages(dialog) {
    try {
        return JSON.parse(dialog.getAttribute('data-i18n') || '{}');
    } catch (_e) {
        return {};
    }
}

/** Show *message* in the alert line; cleared first, so the same message is announced again. */
function show(box, message) {
    if (!box) return;
    box.textContent = '';
    box.hidden = !message;
    if (!message) return;
    window.requestAnimationFrame(function () {
        box.textContent = message;
    });
}

async function send(api, action, id) {
    let response;
    try {
        response = await window.spFetch(api + 'redactions/' + encodeURIComponent(id) + '/' + action + '/', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
            body: JSON.stringify({ confirm: true }),
        });
    } catch (_e) {
        return { ok: false, status: 0, data: null };
    }
    let data = null;
    if ((response.headers.get('content-type') || '').includes('json')) {
        try { data = await response.json(); } catch (_e) { /* no body */ }
    }
    return { ok: response.ok, status: response.status, data };
}

/** The notice to show after *action* succeeded with *data*. */
function noticeFor(dialog, action, data) {
    if (action === 'undo' && data && data.span_placed === false) {
        if (data.unplaced === 'hidden') return 'undone_hidden';
        if (data.unplaced === 'purged') return 'undone_purged';
        return 'undone_unplaced';
    }
    return dialog.getAttribute('data-notice') || '';
}

/** The History tab again, with *notice* and the redaction's row as the fragment. */
function reopenHistory(id, notice) {
    const url = new URL(window.location.href);
    url.searchParams.set('tab', 'history');
    if (notice) url.searchParams.set('notice', notice);
    url.hash = ROW_PREFIX + id;
    const sameDocument = url.pathname === window.location.pathname && url.search === window.location.search;
    window.location.assign(url.toString());
    // Only the fragment changed (a second action with the same notice): that does not load the page again by itself.
    if (sameDocument) window.location.reload();
}

/** After an action, put the focus on the redaction's row named by the fragment. */
function focusRedactionRow() {
    const hash = window.location.hash.slice(1);
    if (!hash.startsWith(ROW_PREFIX)) return;
    const row = document.getElementById(hash);
    if (row) row.focus();
}

function initDialog(dialog) {
    const action = dialog.getAttribute('data-sp-redaction-dialog') || '';
    const form = dialog.querySelector('[data-sp-redaction-form]');
    if (!ACTIONS.has(action) || !form) return;
    const error = dialog.querySelector('[data-sp-redaction-error]');
    const status = dialog.querySelector('[data-sp-redaction-busy]');
    const target = dialog.querySelector('[data-sp-redaction-target-text]');
    const submit = form.querySelector('[type="submit"]');
    const buttons = Array.from(dialog.querySelectorAll('button'));
    const i18n = messages(dialog);
    const api = dialog.getAttribute('data-api') || '';
    let redaction = '';
    let busy = false;

    function setBusy(on) {
        busy = on;
        buttons.forEach(function (button) {
            if (on) button.setAttribute('aria-disabled', 'true');
            else button.removeAttribute('aria-disabled');
        });
        if (status) status.textContent = on ? status.getAttribute('data-label') || '' : '';
    }

    dialog.addEventListener('sp:modal-open', function (e) {
        const opener = e.detail && e.detail.opener;
        redaction = opener ? opener.getAttribute('data-sp-redaction') || '' : '';
        if (target) target.textContent = opener ? opener.getAttribute('data-sp-redaction-target') || '' : '';
        show(error, '');
    });
    // While the request runs, neither Escape nor Cancel nor the close button closes the dialog.
    dialog.addEventListener('cancel', function (e) {
        if (busy) e.preventDefault();
    });
    dialog.addEventListener('click', function (e) {
        if (busy && e.target.closest('[data-close-modal]')) {
            e.preventDefault();
            e.stopPropagation();
        }
    }, true);

    form.addEventListener('submit', async function (e) {
        e.preventDefault();
        if (busy || !redaction) return;
        setBusy(true);
        const result = await send(api, action, redaction);
        if (result.ok) {
            reopenHistory(redaction, noticeFor(dialog, action, result.data));
            return;
        }
        setBusy(false);
        if (result.status === 401) {
            show(error, i18n.signedOut || i18n.failed);
        } else {
            show(error, result.data ? apiErrorMessage(result.data, i18n.failed) : i18n.failed);
        }
        if (submit) submit.focus();
    });
}

export function initRedactionActions() {
    focusRedactionRow();
    document.querySelectorAll('[data-sp-redaction-dialog]').forEach(initDialog);
}
