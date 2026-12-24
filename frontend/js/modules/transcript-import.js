/* Meeting page: the import dialog (pages/meetings/_import.html), the recording control
   (pages/meetings/_media.html), and the speaker mapping screen (pages/meetings/speakers.html).

   Import dialog (a <dialog> opened by modal.js):
   - "Upload a file" or "Paste text" shows one of the two fields; the other is cleared, so only
     the chosen transcript is sent.
   - Preview posts the form with htmx and puts the report under the fields. Changing the file,
     the text, the format or the offset clears the report, so Import (a button of the report)
     always imports what was previewed. The report's own choice (replace or add after) shows the
     warnings that apply to it. Each consequence shown (removing links on a replace, bringing back
     redacted text) has its own checkbox, sent as its own flag; Import stays disabled until every
     shown one is ticked. A hidden one (links, when adding after) is disabled, so it is not sent.
   - The server answers a refusal the person can act on with a report too (any status); a
     stored import answers HX-Redirect. After a swap the report's heading takes the focus.
   - On opening, the title takes the focus; closing gives it back to the button (modal.js).
   - The dialog of a speech transcript waiting for an import (_speech_pending.html) works the same
     way, without the file fields: its form sends only the mode and the confirmations. It lives in
     the speech panel, which htmx swaps, so dialogs that arrive with a swap are set up too.

   Recording control: Upload sends the chosen file to the media API with a progress bar; a file
   over the limit is refused before anything is sent, and the server's refusal is shown in place
   without a reload. Delete asks first (the transcript stays). Both reload the page when done.

   Speaker screen: a sample's play button seeks the page's player to its time and plays; a
   recording that fails to load is loaded again a few times (media-retry.js). */
import { apiErrorMessage } from '../lib/api-error';
import { askConfirm } from './confirm-dialog';
import { keepLoading } from './media-retry';

const RESULT = '[data-sp-import-result]';

function readJson(el, name) {
    try {
        return JSON.parse(el.getAttribute(name) || '{}');
    } catch (_e) {
        return {};
    }
}

/* ---- Import dialog ---- */

function clearReport(dialog) {
    const result = dialog.querySelector(RESULT);
    if (result && result.firstChild) result.textContent = '';
}

function showSource(dialog, source) {
    dialog.querySelectorAll('[data-sp-import-pane]').forEach((pane) => {
        const on = pane.getAttribute('data-sp-import-pane') === source;
        pane.hidden = !on;
        if (on) return;
        // The other field is emptied so the form sends one transcript only.
        pane.querySelectorAll('input[type="file"], textarea').forEach((field) => { field.value = ''; });
    });
}

/** Import is enabled only when every confirmation that applies is ticked; one that does not is not sent. */
function syncConfirmations(dialog) {
    let missing = false;
    let removesLinks = false;
    dialog.querySelectorAll('[data-sp-import-confirm]').forEach((box) => {
        const applies = !box.closest('[hidden]');
        box.disabled = !applies;
        if (applies && !box.checked) missing = true;
        if (applies && box.name === 'force_links') removesLinks = true;
    });
    dialog.querySelectorAll('[data-sp-import-submit]').forEach((button) => {
        button.disabled = missing;
        // A replace that removes links is destructive: danger colour, else the usual primary.
        if (button.hasAttribute('data-sp-import-destructive')) {
            button.classList.toggle('sp-btn-danger', removesLinks);
            button.classList.toggle('sp-btn-primary', !removesLinks);
        }
    });
}

function showMode(dialog) {
    const chosen = dialog.querySelector('[data-sp-import-mode]:checked');
    const mode = chosen ? chosen.value : 'replace';
    dialog.querySelectorAll('[data-sp-import-when]').forEach((el) => {
        el.hidden = el.getAttribute('data-sp-import-when') !== mode;
    });
    syncConfirmations(dialog);
}

function initImportDialog(dialog) {
    if (dialog.spImportReady) return;
    dialog.spImportReady = true;
    dialog.addEventListener('sp:modal-open', () => {
        const title = dialog.querySelector('[data-sp-import-title]');
        if (title) title.focus();
    });
    dialog.addEventListener('change', (event) => {
        const target = event.target;
        if (target.matches('[data-sp-import-source]')) {
            showSource(dialog, target.value);
            clearReport(dialog);
        } else if (target.matches('[data-sp-import-mode]')) {
            showMode(dialog);
        } else if (target.matches('[data-sp-import-confirm]')) {
            syncConfirmations(dialog);
        } else if (target.closest('.sp-import-source, .sp-import-options')) {
            clearReport(dialog);
        }
    });
    dialog.addEventListener('input', (event) => {
        if (event.target.matches('textarea, #sp-import-offset')) clearReport(dialog);
    });
    // The report comes back for refusals too (413, 422...): show it rather than drop it.
    dialog.addEventListener('htmx:beforeSwap', (event) => {
        const status = event.detail.xhr ? event.detail.xhr.status : 0;
        if (status >= 400 && status < 500 && status !== 401 && status !== 403 && status !== 404) {
            event.detail.shouldSwap = true;
            event.detail.isError = false;
        }
    });
    dialog.addEventListener('htmx:afterSwap', (event) => {
        if (!event.detail.target || !event.detail.target.matches(RESULT)) return;
        showMode(dialog);
        const heading = event.detail.target.querySelector('[data-sp-import-focus]');
        if (heading) heading.focus();
    });
    dialog.addEventListener('close', () => clearReport(dialog));
}

/* ---- Recording control ---- */

function createMediaControl(box) {
    const i18n = readJson(box, 'data-i18n');
    const url = box.getAttribute('data-url');
    const fileInput = box.querySelector('[data-sp-media-file]');
    const uploadBtn = box.querySelector('[data-sp-media-upload]');
    const progressBox = box.querySelector('[data-sp-media-progress]');
    const progress = progressBox ? progressBox.querySelector('progress') : null;
    const status = box.querySelector('[data-sp-media-status]');
    const errorBox = box.querySelector('[data-sp-media-error]');
    let busy = false;

    function say(text) {
        if (status) status.textContent = text || '';
    }

    function fail(text) {
        say('');
        if (progressBox) progressBox.hidden = true;
        if (errorBox) {
            errorBox.textContent = text;
            errorBox.hidden = !text;
        }
        if (fileInput) fileInput.setAttribute('aria-invalid', text ? 'true' : 'false');
        busy = false;
        if (uploadBtn) uploadBtn.removeAttribute('aria-disabled');
    }

    /* The limit, read when a file is checked. */
    function maxBytes() {
        return Number(box.getAttribute('data-max-bytes')) || 0;
    }

    function tooLarge(file) {
        const mb = (file.size / (1024 * 1024)).toFixed(1);
        return (i18n.tooLarge || '').replace('%(size)s', mb);
    }

    function answerError(xhr) {
        try {
            return apiErrorMessage(JSON.parse(xhr.responseText), i18n.failed || '');
        } catch (_e) {
            return i18n.failed || '';
        }
    }

    function upload() {
        if (busy) return;
        const file = fileInput && fileInput.files && fileInput.files[0];
        if (!file) { fail(i18n.choose || ''); return; }
        if (maxBytes() && file.size > maxBytes()) { fail(tooLarge(file)); return; }
        fail('');
        busy = true;
        if (uploadBtn) uploadBtn.setAttribute('aria-disabled', 'true');
        const body = new FormData();
        body.append('file', file);
        const xhr = new XMLHttpRequest();
        xhr.open('POST', url);
        xhr.setRequestHeader('X-CSRF-Token', window._getCsrfToken());
        xhr.upload.addEventListener('progress', (event) => {
            if (!event.lengthComputable || !progress) return;
            const percent = Math.round((event.loaded / event.total) * 100);
            progress.value = percent;
            say(`${i18n.uploading || ''} ${percent}%`);
            if (percent >= 100) say(i18n.processing || '');
        });
        xhr.addEventListener('load', () => {
            if (xhr.status >= 200 && xhr.status < 300) {
                window.location.reload();
                return;
            }
            fail(answerError(xhr));
        });
        xhr.addEventListener('error', () => fail(i18n.failed || ''));
        if (progressBox) progressBox.hidden = false;
        if (progress) progress.value = 0;
        say(i18n.uploading || '');
        xhr.send(body);
    }

    async function remove(button) {
        if (busy || !askConfirm(button.getAttribute('data-confirm-text'))) return;
        busy = true;
        try {
            const res = await window.spFetch(url, { method: 'DELETE' });
            if (res.ok) {
                window.location.reload();
                return;
            }
            let message = i18n.deleteFailed || '';
            try { message = apiErrorMessage(await res.json(), message); } catch (_e) { /* keep the fallback */ }
            fail(message);
        } catch (_e) {
            fail(i18n.deleteFailed || '');
        }
    }

    if (fileInput) {
        fileInput.addEventListener('change', () => {
            const file = fileInput.files && fileInput.files[0];
            fail(file && maxBytes() && file.size > maxBytes() ? tooLarge(file) : '');
        });
    }
    box.addEventListener('click', (event) => {
        if (event.target.closest('[data-sp-media-upload]')) {
            upload();
            return;
        }
        const del = event.target.closest('[data-sp-media-delete]');
        if (del) remove(del);
    });
}

/* ---- Speaker screen ---- */

function initSpeakerPlay() {
    document.addEventListener('click', (event) => {
        const button = event.target.closest('[data-sp-speaker-play]');
        if (!button) return;
        const player = document.querySelector('[data-sp-speaker-player]');
        if (!player) return;
        player.currentTime = Number(button.getAttribute('data-sp-speaker-play'));
        const playing = player.play();
        if (playing && playing.catch) playing.catch(() => {});
    });
}

export function initTranscriptImport() {
    // The transcript import dialog, and the one of a speech transcript waiting for an import.
    document.querySelectorAll('[data-sp-import-dialog]').forEach(initImportDialog);
    // The speech panel brings the second one with htmx when a transcript comes back while the page is open.
    document.addEventListener('htmx:afterSettle', () => {
        document.querySelectorAll('[data-sp-import-dialog]').forEach(initImportDialog);
    });
    document.querySelectorAll('[data-sp-media]').forEach(createMediaControl);
    const speakerPlayer = document.querySelector('[data-sp-speaker-player]');
    if (speakerPlayer) {
        const box = speakerPlayer.closest('.sp-transcript-player');
        keepLoading(speakerPlayer, box);
        initSpeakerPlay();
    }
}
