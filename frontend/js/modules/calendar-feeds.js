/**
 * My account, Calendar feeds (/my/calendar-feeds/).
 *
 * After a feed is created or rotated, the server answers the POST with the page and the feed's
 * address in a read-only field ([data-sp-calfeed-reveal]); that answer is the only place the
 * address exists. This module:
 *
 * - replaces the POST's history entry with the plain page address ([data-sp-calfeed-page]), so a
 *   reload fetches the page again (showing only the address prefix) instead of posting the form a
 *   second time, and Back never returns to the address;
 * - moves focus to the panel's heading, so a screen reader reads the result of the action;
 * - copies the address with the Copy button ([data-sp-calfeed-copy]) and says so in the status
 *   line; where the clipboard is not available, selects the address and asks the reader to copy it;
 * - selects the whole address when the field gets focus or is tapped, so it is easy to copy by hand
 *   on a phone.
 */

import { announce, writeClipboard } from '../lib/clipboard';

const URL_FIELD = '[data-sp-calfeed-url]';

function selectAll(field) {
    field.focus();
    field.setSelectionRange(0, field.value.length);
}

async function copyAddress(button) {
    const panel = button.closest('[data-sp-calfeed-reveal]');
    const field = panel ? panel.querySelector(URL_FIELD) : null;
    if (!field) return;
    const status = panel.querySelector('[data-sp-calfeed-copy-status]');
    if (await writeClipboard(field.value)) {
        announce(status, button.getAttribute('data-msg-copied'));
        return;
    }
    selectAll(field);
    announce(status, button.getAttribute('data-msg-manual'));
}

function forgetPost(page) {
    const clean = page.getAttribute('data-sp-calfeed-page');
    if (clean && window.history && window.history.replaceState) {
        window.history.replaceState(null, '', clean);
    }
}

export function initCalendarFeeds() {
    const page = document.querySelector('[data-sp-calfeed-page]');
    if (!page) return;
    const reveal = page.querySelector('[data-sp-calfeed-reveal]');
    if (reveal) {
        forgetPost(page);
        const heading = reveal.querySelector('[data-sp-calfeed-reveal-heading]');
        if (heading) heading.focus();
    }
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
    page.addEventListener('focusin', (event) => {
        const field = event.target && event.target.closest ? event.target.closest(URL_FIELD) : null;
        if (field) field.select();
    });
}
