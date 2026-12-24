/* The page-wide notice of base.html ([data-sp-page-notice]): shows, once, the message a page
   kept before it reloaded (lib/page-notice.js), such as "Dates saved: 3 issues moved."

   Two parts, so the message is seen at once and heard once:
   - the box (icon, text, Dismiss) is shown as soon as the page runs its scripts. Its text is
     aria-hidden, since screen readers get the same words from the region below; the box is a
     group named by that region, so touching it (VoiceOver on iOS, NVDA mouse tracking) reads
     the message;
   - a polite live region, in the page from the start (a region added or shown together with
     its text is often not announced), gets the text once the page has loaded and a moment
     more (afterReloadSay), when the screen reader has read the new page. It keeps the text,
     so it can be found again in browse mode, until the box is dismissed.
   Dismissing puts the focus on the page heading (else <main>), not on the page top. */
import {afterReloadSay, takePageNotice} from '../lib/page-notice';

function parts(root) {
    return {
        live: root.querySelector('[data-sp-page-notice-live]'),
        box: root.querySelector('[data-sp-page-notice-box]'),
        text: root.querySelector('[data-sp-page-notice-text]'),
        close: root.querySelector('[data-sp-page-notice-close]')
    };
}

/* Focus *el* for this once: the tabindex goes again when it loses focus. */
function focusOnce(el) {
    if (!el.hasAttribute('tabindex')) {
        el.setAttribute('tabindex', '-1');
        el.classList.add('sp-focus-landing');
        el.addEventListener('blur', function () {
            el.removeAttribute('tabindex');
            el.classList.remove('sp-focus-landing');
        }, {once: true});
    }
    el.focus({preventScroll: true});
}

function dismiss(root) {
    var p = parts(root);
    var hadFocus = root.contains(document.activeElement);
    p.box.hidden = true;
    p.text.textContent = '';
    p.live.textContent = '';
    if (!hadFocus) return;
    var main = root.closest('main') || document.querySelector('main');
    var target = (main && main.querySelector('h1')) || main;
    if (target) focusOnce(target);
}

/** Show *text* in the notice *root* now, and read it out through *later* (default: afterReloadSay). */
export function showPageNotice(root, text, later) {
    if (!root || !text) return;
    var p = parts(root);
    p.text.textContent = text;
    p.box.hidden = false;
    p.live.textContent = '';
    (later || afterReloadSay)(function () {
        if (!p.box.hidden) p.live.textContent = text;
    });
}

export function initPageNotice() {
    var root = document.querySelector('[data-sp-page-notice]');
    if (!root) return;
    parts(root).close.addEventListener('click', function () { dismiss(root); });
    showPageNotice(root, takePageNotice());
}
