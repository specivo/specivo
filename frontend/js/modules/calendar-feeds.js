/**
 * My account, Calendar feeds (/my/calendar-feeds/).
 *
 * After a feed is created or rotated, the server answers the POST with the page and the feed's
 * address in a read-only field ([data-sp-calfeed-reveal]); that answer is the only place the
 * address exists. This module:
 *
 * - replaces the history entry of every POST answer (a feed created or rotated, or a form error)
 *   with the plain page address ([data-sp-calfeed-page]), so a reload fetches the page again
 *   (showing only the address prefix) instead of posting the form a second time, and Back never
 *   returns to the address;
 * - disables "Create feed" once the form is sent, so a double click cannot create two feeds;
 * - moves focus to the panel's heading, so a screen reader reads the result of the action;
 * - copies the address with the Copy button ([data-sp-calfeed-copy]) and says so in the status
 *   line; where the Clipboard API is not available (an instance served over plain HTTP), copies the
 *   selected field with the older copy command, and failing that selects the address and asks the
 *   reader to copy it;
 * - after a form error, moves focus to the first field in error; after "Feed revoked", to the notice;
 * - removes the address panel when the page is left (pagehide), and reloads a page restored from the
 *   back/forward cache, which keeps pages in memory even when they are no-store;
 * - selects the whole address when the field gets focus or is tapped, so it is easy to copy by hand
 *   on a phone.
 */

import { announce, writeClipboard } from '../lib/clipboard';

const URL_FIELD = '[data-sp-calfeed-url]';

function selectAll(field) {
    field.focus();
    field.setSelectionRange(0, field.value.length);
}

/** Copy the field's text with the selection copy command (works on insecure origins too). */
function copySelected(field) {
    // iOS Safari does not select text in a read-only field.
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

async function copyAddress(button) {
    const panel = button.closest('[data-sp-calfeed-reveal]');
    const field = panel ? panel.querySelector(URL_FIELD) : null;
    if (!field) return;
    const status = panel.querySelector('[data-sp-calfeed-copy-status]');
    if (await writeClipboard(field.value) || copySelected(field)) {
        announce(status, button.getAttribute('data-msg-copied'));
        return;
    }
    // The message first, then the field: focusing it reads the long address aloud.
    announce(status, button.getAttribute('data-msg-manual'));
    setTimeout(() => selectAll(field), 150);
}

/** Focus the first field in error, else the "Feed revoked" notice. */
function focusOutcome(page) {
    const invalid = page.querySelector('.sp-calfeed-form [aria-invalid="true"]');
    if (invalid) {
        invalid.focus();
        return;
    }
    const notice = page.querySelector('[data-sp-calfeed-notice]');
    if (notice) notice.focus();
}

function forgetPost(page) {
    const clean = page.getAttribute('data-sp-calfeed-page');
    if (!clean || window.location.pathname === new URL(clean, window.location.href).pathname) return;
    if (window.history && window.history.replaceState) {
        window.history.replaceState(null, '', clean);
    }
}

export function initCalendarFeeds() {
    const page = document.querySelector('[data-sp-calfeed-page]');
    if (!page) return;
    forgetPost(page);
    const reveal = page.querySelector('[data-sp-calfeed-reveal]');
    if (reveal) {
        const heading = reveal.querySelector('[data-sp-calfeed-reveal-heading]');
        if (heading) heading.focus();
        window.addEventListener('pagehide', () => { reveal.remove(); });
    } else {
        focusOutcome(page);
    }
    window.addEventListener('pageshow', (event) => {
        if (event.persisted) window.location.reload();
    });
    page.addEventListener('click', (event) => {
        const target = event.target;
        if (!target || !target.closest) return;
        const button = target.closest('[data-sp-calfeed-copy]');
        if (button) {
            event.preventDefault();
            copyAddress(button);
            return;
        }
        const field = target.closest(URL_FIELD);
        if (field) selectAll(field);
    });
    const form = page.querySelector('.sp-calfeed-form');
    if (form) {
        const requests = form.querySelector('input[name="kinds"][value="requests"]');
        form.addEventListener('change', (event) => {
            if (requests && event.target.matches('input[name="scope"]')) {
                requests.checked = event.target.value === 'me';
            }
        });
    }
    page.addEventListener('submit', (event) => {
        const form = event.target;
        if (!form || !form.matches || !form.matches('.sp-calfeed-form')) return;
        const button = form.querySelector('[type="submit"]');
        if (button) button.disabled = true;
    });
    page.addEventListener('focusin', (event) => {
        const field = event.target && event.target.closest ? event.target.closest(URL_FIELD) : null;
        if (field) field.select();
    });
}
