/* The page-wide notice of base.html ([data-sp-page-notice]): shows, once, the message a page
   kept before it reloaded (lib/page-notice.js), such as "Dates saved: 3 issues moved."

   Two parts, so the message is seen at once and heard once:
   - the box (icon, text, Dismiss) is shown as soon as the page runs its scripts; its text is
     aria-hidden, since screen readers get the same words from the region below;
   - a polite live region, in the page from the start (a region added or shown together with
     its text is often not announced), gets the text a moment after load, once the screen
     reader has started on the new page. It keeps the text, so it can be read again in
     browse mode, until the box is dismissed.
   Dismissing puts the focus on the main content, not on the page top. */
import {takePageNotice} from '../lib/page-notice';

/* Wait before writing into the region: right at load some screen readers drop the update. */
export var ANNOUNCE_DELAY_MS = 400;

function parts(root) {
    return {
        live: root.querySelector('[data-sp-page-notice-live]'),
        box: root.querySelector('[data-sp-page-notice-box]'),
        text: root.querySelector('[data-sp-page-notice-text]'),
        close: root.querySelector('[data-sp-page-notice-close]')
    };
}

function dismiss(root) {
    var p = parts(root);
    var hadFocus = root.contains(document.activeElement);
    p.box.hidden = true;
    p.text.textContent = '';
    p.live.textContent = '';
    if (!hadFocus) return;
    var main = root.closest('main') || document.querySelector('main');
    if (!main) return;
    if (!main.hasAttribute('tabindex')) main.setAttribute('tabindex', '-1');
    main.focus({preventScroll: true});
}

/** Show *text* in the notice *root*, and read it out after *delay* ms. */
export function showPageNotice(root, text, delay) {
    if (!root || !text) return;
    var p = parts(root);
    p.text.textContent = text;
    p.box.hidden = false;
    /* Cleared first, so the same text twice in a row is read again. */
    p.live.textContent = '';
    window.setTimeout(function () { p.live.textContent = text; }, delay === undefined ? ANNOUNCE_DELAY_MS : delay);
}

export function initPageNotice() {
    var root = document.querySelector('[data-sp-page-notice]');
    if (!root) return;
    parts(root).close.addEventListener('click', function () { dismiss(root); });
    showPageNotice(root, takePageNotice());
}
