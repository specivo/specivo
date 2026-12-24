/* A one-shot status message that survives a reload (or a move to another page of this tab).

   Many saves end with window.location.reload(): the new page shows the new values, but nothing
   tells a screen reader user that the save worked. A page keeps the message here before it
   reloads; modules/page-notice.js shows it once on the page that loads next, in the page-wide
   polite live region of base.html ([data-sp-page-notice]), and forgets it.

   The note lives in sessionStorage (this tab only) and is shown only on the page it was meant
   for, and only shortly after it was written, so a reload that did not happen never surfaces it
   on some later page. */

var KEY = 'sp-page-notice';

/* How long a kept note stays valid: enough for a slow reload, not for a later visit. */
export var MAX_AGE_MS = 60000;

/* A message said after a reload waits this long past `load`: before that, screen readers are still
   reading the new page (NVDA's say-all, JAWS building its buffer, VoiceOver's "page loaded") and
   drop or cut a polite update. live-issue.js uses the same delay for its own reload message. */
export var AFTER_RELOAD_SAY_DELAY_MS = 1000;

/** Run *fn* once the page has loaded and AFTER_RELOAD_SAY_DELAY_MS more have passed. */
export function afterReloadSay(fn) {
    var later = function () { window.setTimeout(fn, AFTER_RELOAD_SAY_DELAY_MS); };
    if (document.readyState === 'complete') later();
    else window.addEventListener('load', later, {once: true});
}

function pathOf(url) {
    try {
        return new URL(url || window.location.href, window.location.href).pathname;
    } catch (_e) {
        return window.location.pathname;
    }
}

/** Keep *text* for the next load of *url* (default: this page). Without storage it is skipped. */
export function keepPageNotice(text, url) {
    if (!text) return;
    try {
        window.sessionStorage.setItem(KEY, JSON.stringify({path: pathOf(url), text: String(text), at: Date.now()}));
    } catch (_e) { /* storage unavailable: the page still reloads, without the message */ }
}

/** Keep *text* for this page and reload it. */
export function reloadWithNotice(text) {
    keepPageNotice(text);
    window.location.reload();
}

/** The message kept for this page ('' when none), taken out so it is shown once. */
export function takePageNotice(now) {
    var raw;
    try {
        raw = window.sessionStorage.getItem(KEY);
        if (raw === null) return '';
        window.sessionStorage.removeItem(KEY);
    } catch (_e) {
        return '';
    }
    try {
        var note = JSON.parse(raw);
        var age = (now === undefined ? Date.now() : now) - Number(note.at);
        if (note.path !== window.location.pathname || !(age >= 0 && age <= MAX_AGE_MS)) return '';
        return String(note.text || '');
    } catch (_e) {
        return '';
    }
}
