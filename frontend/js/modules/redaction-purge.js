/* Meeting page, History tab: "Purge text permanently" on a redaction's row (signed-in administrators only).

   The row's button ([data-sp-purge="<redaction id>"]) opens the confirm dialog ([data-sp-purge-dialog],
   pages/meetings/_history.html) through modal.js, which keeps the focus in it, closes it on Escape and
   gives the focus back to the button. Confirming sends POST {api}redactions/{id}/purge/ with
   {"confirm": true}; on success the History tab is loaded again, so the row reads "Text purged" and
   the hidden text is gone from it. A refusal stays in the dialog, in its alert line. The REST route
   checks who may purge itself; texts are set with textContent. */

import { apiErrorMessage } from '../lib/api-error';

function messages(dialog) {
    try {
        return JSON.parse(dialog.getAttribute('data-i18n') || '{}');
    } catch (_e) {
        return {};
    }
}

function show(box, message) {
    if (!box) return;
    box.textContent = message || '';
    box.hidden = !message;
}

async function purge(api, id) {
    let response;
    try {
        response = await window.spFetch(api + 'redactions/' + encodeURIComponent(id) + '/purge/', {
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

export function initRedactionPurge() {
    const dialog = document.querySelector('[data-sp-purge-dialog]');
    if (!dialog) return;
    const form = dialog.querySelector('[data-sp-purge-form]');
    const error = dialog.querySelector('[data-sp-purge-error]');
    const submit = form ? form.querySelector('[type="submit"]') : null;
    const i18n = messages(dialog);
    const api = dialog.getAttribute('data-api') || '';
    let target = '';
    let busy = false;

    dialog.addEventListener('sp:modal-open', function (e) {
        const opener = e.detail && e.detail.opener;
        target = opener ? opener.getAttribute('data-sp-purge') || '' : '';
        show(error, '');
    });

    if (!form) return;
    form.addEventListener('submit', async function (e) {
        e.preventDefault();
        if (busy || !target) return;
        busy = true;
        if (submit) submit.disabled = true;
        const result = await purge(api, target);
        if (result.ok) {
            window.location.reload();
            return;
        }
        busy = false;
        if (submit) submit.disabled = false;
        if (result.status === 401) {
            show(error, i18n.signedOut || i18n.failed);
        } else {
            show(error, result.data ? apiErrorMessage(result.data, i18n.failed) : i18n.failed);
        }
    });
}
