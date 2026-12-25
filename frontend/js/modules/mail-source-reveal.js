/**
 * Administration → Incoming mail → Sources: the panel that shows a new source's URL and secret, or
 * a rotated secret, once ([data-sp-mail-reveal]).
 *
 * The server answers the POST with the page and the credential in read-only fields; nothing else
 * holds it. This module:
 *
 * - replaces the history entry of the POST answer with the plain page address
 *   ([data-sp-mail-page]), so a reload does not post the form again and Back never shows the secret;
 * - moves focus to the panel's heading, so a screen reader reads it first;
 * - copies a field with its Copy button ([data-sp-mail-copy="<field id>"]) and says so in the
 *   panel's status line; without the Clipboard API, copies the selected field with the older copy
 *   command, and failing that selects the text and asks the reader to copy it;
 * - removes the panel when the page is left (pagehide), and reloads a page restored from the
 *   back/forward cache.
 */

import { announce, writeClipboard } from '../lib/clipboard';

function selectAll(field) {
    field.focus();
    field.setSelectionRange(0, field.value.length);
}

function copySelected(field) {
    field.readOnly = false;
    selectAll(field);
    let copied;
    try {
        copied = document.execCommand('copy');
    } catch (_e) {
        copied = false;
    }
    field.readOnly = true;
    return copied;
}

async function copyField(button, panel) {
    const field = document.getElementById(button.getAttribute('data-sp-mail-copy') || '');
    if (!field) return;
    const status = panel.querySelector('[data-sp-mail-copy-status]');
    if (await writeClipboard(field.value) || copySelected(field)) {
        announce(status, button.getAttribute('data-msg-copied'));
        return;
    }
    announce(status, button.getAttribute('data-msg-manual'));
    setTimeout(() => selectAll(field), 150);
}

function forgetPost(page) {
    const clean = page.getAttribute('data-sp-mail-page');
    if (!clean || !window.history || !window.history.replaceState) return;
    if (window.location.pathname !== new URL(clean, window.location.href).pathname) {
        window.history.replaceState(null, '', clean);
    }
}

export function initMailSourceReveal() {
    const page = document.querySelector('[data-sp-mail-page]');
    if (!page) return;
    forgetPost(page);
    const panel = page.querySelector('[data-sp-mail-reveal]');
    if (!panel) return;
    const heading = panel.querySelector('[data-sp-mail-reveal-heading]');
    if (heading) heading.focus();
    window.addEventListener('pagehide', () => { panel.remove(); });
    window.addEventListener('pageshow', (event) => {
        if (event.persisted) window.location.reload();
    });
    panel.addEventListener('click', (event) => {
        const target = event.target;
        const button = target && target.closest ? target.closest('[data-sp-mail-copy]') : null;
        if (button) {
            event.preventDefault();
            copyField(button, panel);
        }
    });
    panel.addEventListener('focusin', (event) => {
        const field = event.target;
        if (field && field.matches && field.matches('input[readonly]')) field.select();
    });
}
