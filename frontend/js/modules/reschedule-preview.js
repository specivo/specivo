/* The reschedule preview dialog (pages/_reschedule_preview.html).

   Before dates are saved, the dialog shows which other issues the change
   would move along their `precedes` relations, and lets the person apply the
   whole cascade, change only the requested issues, or cancel.

   Event API (for the issue page, bulk edit and the timeline):

     el.dispatchEvent(new CustomEvent('sp:reschedule-preview', {bubbles: true, detail: {
         changes: [{issue: 'ACME-1', start_date: '2026-12-08', due_date: '2026-12-10'}],  // 1..100, ISO dates
         mode: 'push',            // or 'shift'; default 'push'
         allowShift: false,       // show "Move followers by the same amount" (checked = mode 'shift')
         allowOnly: false,        // offer "Change only this issue" (or "... the selected issues")
         skipWhenSimple: false,   // when nothing else moves and nothing blocks: answer 'simple', no dialog
         applyWhenSimple: false   // ... or apply it straight away and answer 'applied'
     }}));

   A change may carry the issue's `lock_version` (the timeline sends the
   dragged bar's): when the issue changed since, the server refuses the
   preview or the apply with 409 conflict_lock_version and the dialog closes
   with the answer 'changed', so the page can read the issue again.

   The answer is `sp:reschedule-result` on the same element, detail
   {action, mode, plan}: 'applied' (the plan was written), 'only' (the
   person chose to change only the requested issues: the page saves them
   itself; lib/reschedule.js savedNotice() gives the confirmation to show
   after the reload), 'simple' (see skipWhenSimple), 'changed' (see above, nothing was
   written) or 'cancelled'. Focus returns to
   the element. Once Apply was pressed the dialog cannot be cancelled until
   the server answers, so 'applied' always reaches the page; a request sent
   meanwhile is answered 'cancelled'. lib/reschedule.js wraps this in a
   promise.

   A button with data-sp-reschedule='{"changes": [...]}' (the conflict
   notice's "Fix dates") opens the dialog and reloads the page once applied.

   The plan is HTML rendered by the server (/partials/scheduling/preview/):
   it names only issues the reader may see, escaped. Applying posts to
   /api/v1/scheduling/apply/ with the plan's token through spFetch (CSRF);
   "Dates changed meanwhile" (409 plan_changed) and a newly blocked cascade
   (403 cascade_blocked) show a message and a fresh preview. A preview does
   not tell whether an issue the reader cannot see would move (it only says
   such issues follow), so an apply can be refused for one: Apply then stays
   off for that same plan (its token) until the dialog is opened again or an
   apply answers plan_changed, leaving "change only" and cancel. */
import {apiErrorMessage} from '../lib/api-error';
import {readI18n} from '../components/header-timer';
import {reloadWithNotice} from '../lib/page-notice';
import {REQUEST_EVENT, RESULT_EVENT, savedNotice} from '../lib/reschedule';

/* The server's answer to a change naming a lock_version the issue no longer has. */
var STALE_ISSUE = 'conflict_lock_version';

var FOCUSABLE = 'button:not([disabled]):not([hidden]), input:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])';

function isVisible(el) {
    return !el.closest('[hidden]') && el.getClientRects().length > 0;
}

/** The elements Tab may reach inside *root*, in order. */
export function focusables(root) {
    return Array.prototype.filter.call(root.querySelectorAll(FOCUSABLE), isVisible);
}

/** The request with its defaults; null when it names no change. */
export function normalizeRequest(detail) {
    var d = detail || {};
    if (!Array.isArray(d.changes) || !d.changes.length) return null;
    return {
        changes: d.changes.slice(0, 100),
        mode: d.mode === 'shift' ? 'shift' : 'push',
        allowShift: d.allowShift === true,
        allowOnly: d.allowOnly === true,
        skipWhenSimple: d.skipWhenSimple === true,
        applyWhenSimple: d.applyWhenSimple === true
    };
}

async function readError(res, fallback) {
    try {
        var body = await res.json();
        var first = body.errors && body.errors[0];
        return {code: first ? first.code : '', message: apiErrorMessage(body, fallback)};
    } catch (_e) {
        return {code: '', message: fallback};
    }
}

/* Mark *button* unavailable without taking focus away from it (aria-disabled, not disabled). */
function setOff(button, off) {
    button.setAttribute('aria-disabled', off ? 'true' : 'false');
}

function isOff(button) {
    return button.getAttribute('aria-disabled') === 'true';
}

/* Answer *source* without the dialog (a request it cannot take). */
function reply(source, action, mode) {
    source.dispatchEvent(new CustomEvent(RESULT_EVENT, {bubbles: false, detail: {action: action, mode: mode || 'push', plan: null}}));
}

/* The dialog's messages: the visible status line, and two live regions that stay in the
   page (a region added or shown together with its text is often not announced). */
function createVoice(dialog) {
    var status = dialog.querySelector('[data-sp-rsp-status]');
    var polite = dialog.querySelector('[data-sp-rsp-live]');
    var urgent = dialog.querySelector('[data-sp-rsp-alert]');
    var timer = null;

    /* Read *text* out: 'alert' at once (errors), anything else when the reader is free. */
    function announce(text, tone) {
        var region = tone === 'alert' ? urgent : polite;
        clearTimeout(timer);
        polite.textContent = '';
        urgent.textContent = '';
        if (!text) return;
        timer = setTimeout(function () { region.textContent = text; }, 50);
    }

    /* Show *text* in the status line; with a *tone* also read it out. */
    function say(text, tone) {
        status.textContent = text || '';
        if (tone) announce(text, tone);
    }

    return {say: say, announce: announce};
}

function createDialog(dialog) {
    var i18n = readI18n(dialog, {});
    var voice = createVoice(dialog);
    var say = voice.say;
    var scroll = dialog.querySelector('[data-sp-rsp-scroll]');
    var body = dialog.querySelector('[data-sp-rsp-body]');
    var applyBtn = dialog.querySelector('[data-sp-rsp-apply]');
    var onlyBtn = dialog.querySelector('[data-sp-rsp-only]');
    var cancelBtns = dialog.querySelectorAll('[data-sp-rsp-cancel]');
    var modeBox = dialog.querySelector('[data-sp-rsp-mode]');
    var shiftBox = dialog.querySelector('[data-sp-rsp-shift]');
    var title = dialog.querySelector('#sp-rsp-title');

    var current = null;   // {request, source, mode, plan}
    var seq = 0;
    var busy = false;      // a preview or an apply is on its way
    var applying = false;  // an apply was sent: its answer must reach the page, so no cancel now
    var ownCloses = 0;     // close() calls of ours whose (later) close event is still to come

    function planInfo() {
        var root = body.querySelector('[data-sp-rsp-plan]');
        if (!root) return null;
        return {
            token: root.getAttribute('data-plan-token') || '',
            applicable: root.getAttribute('data-applicable') === 'true',
            simple: root.getAttribute('data-simple') === 'true',
            applyLabel: root.getAttribute('data-apply-label') || i18n.applyLabel,
            savedAll: root.getAttribute('data-saved-all') || '',
            savedOnly: root.getAttribute('data-saved-only') || ''
        };
    }

    function syncButtons() {
        var info = current && current.plan;
        var refused = !!info && current.refusedToken === info.token;
        setOff(applyBtn, busy || !info || !info.applicable || refused);
        applyBtn.textContent = info ? info.applyLabel : i18n.applyLabel;
        setOff(onlyBtn, busy);
        cancelBtns.forEach(function (b) { setOff(b, applying); });
        scroll.setAttribute('aria-busy', busy ? 'true' : 'false');
    }

    function answer(action) {
        if (!current) return;
        var done = current;
        current = null;
        busy = false;
        applying = false;
        if (dialog.open) { ownCloses++; dialog.close(); }
        body.replaceChildren();
        say('');
        voice.announce('');
        var source = done.source || document;
        if (source.isConnected && typeof source.focus === 'function') source.focus();
        /* A source taken out of the page meanwhile still gets the answer: its listener waits on it. */
        source.dispatchEvent(new CustomEvent(RESULT_EVENT, {
            bubbles: false,
            detail: {action: action, mode: done.mode, plan: done.plan}
        }));
    }

    /* Open the dialog with focus on its title (announced with its name and the plan's summary);
       once open, take focus back only when it left the dialog. */
    function show() {
        if (!dialog.open) {
            dialog.showModal();
            title.focus();
        } else if (!dialog.contains(document.activeElement)) {
            title.focus();
        }
    }

    function payload(extra) {
        return JSON.stringify(Object.assign({changes: current.request.changes, mode: current.mode}, extra || {}));
    }

    /* The options of a JSON POST that accepts *accept*. */
    function postOptions(accept, json) {
        return {method: 'POST', headers: {'Content-Type': 'application/json', 'Accept': accept}, body: json};
    }

    /* The response of *send()*, or null when the request did not get through. */
    async function attempt(send) {
        try {
            return await send();
        } catch (_e) {
            return null;
        }
    }

    /* The plan fragment's HTML, or {error} with the message to show. */
    async function fetchPlan() {
        var options = postOptions('text/html, application/json;q=0.9', payload());
        var res = await attempt(function () { return spFetch('/partials/scheduling/preview/', options); });
        /* A redirect means the session ended (the login page): not a plan. */
        if (!res || res.redirected) return {error: i18n.failed};
        if (res.status === 429) return {error: i18n.rateLimited};
        if (!res.ok) {
            var err = await readError(res, i18n.failed);
            return {error: err.message, code: err.code};
        }
        return {html: await res.text()};
    }

    /* Put the plan (or the error) in the dialog. */
    function render(result, keep) {
        if (result.error) {
            body.replaceChildren();
            say(result.error, 'alert');
            return;
        }
        /* Our own server's fragment, every value escaped by Jinja; a template parses it without running anything. */
        var tpl = document.createElement('template');
        tpl.innerHTML = result.html;
        body.replaceChildren(tpl.content);
        current.plan = planInfo();
        say(keep || '');
    }

    /* Read out the new plan in a dialog that was already open (on opening, the title's
       description carries the summary). */
    function announcePlan(keep) {
        var summary = body.querySelector('#sp-rsp-summary');
        var text = [keep || '', summary ? summary.textContent.trim() : ''].join(' ').trim();
        voice.announce(text, keep ? 'alert' : 'polite');
    }

    /* Ask the server for the plan and show it; *keep* is a message that stays shown. */
    async function preview(keep) {
        var mine = ++seq;
        var req = current;
        busy = true;
        req.plan = null;
        syncButtons();
        /* Shown, not read out: the region is aria-busy until the plan is in. */
        say(keep || i18n.loading);
        var result = await fetchPlan();
        if (current !== req || mine !== seq) return;
        busy = false;
        if (result.code === STALE_ISSUE) { answer('changed'); return; }
        render(result, keep);
        syncButtons();
        var simple = !dialog.open && req.plan && req.plan.simple;
        if (simple && req.request.applyWhenSimple) { await apply(); return; }
        if (simple && req.request.skipWhenSimple) { answer('simple'); return; }
        var wasOpen = dialog.open;
        show();
        if (wasOpen && !result.error) announcePlan(keep);
    }

    /* After a refused apply: a fresh preview for a plan that went stale, else the error. */
    async function applyRefused(res) {
        var req = current;
        var err = res ? await readError(res, i18n.applyFailed) : {code: '', message: i18n.applyFailed};
        if (current !== req) return;
        if (err.code === STALE_ISSUE) { answer('changed'); return; }
        if (err.code === 'plan_changed') { req.refusedToken = null; await preview(i18n.changed); return; }
        if (err.code === 'cascade_blocked') {
            /* The same plan would be refused again: Apply stays off until the plan changes. */
            req.refusedToken = req.plan ? req.plan.token : null;
            await preview(i18n.blocked);
            return;
        }
        say(res && res.status === 429 ? i18n.rateLimited : err.message, 'alert');
        syncButtons();
        show();
    }

    async function apply() {
        var req = current;
        if (!req || !req.plan || busy) return;
        busy = true;
        applying = true;
        syncButtons();
        say(i18n.applying, 'polite');
        var options = postOptions('application/json', payload({plan_token: req.plan.token}));
        var res = await attempt(function () { return spFetch('/api/v1/scheduling/apply/', options); });
        if (current !== req) return;
        busy = false;
        applying = false;
        if (res && res.ok) { answer('applied'); return; }
        await applyRefused(res);
    }

    function open(source, request) {
        /* The dates being saved must be answered first; a new request waits for no one. */
        if (applying) { reply(source, 'cancelled', request.mode); return; }
        if (current) answer('cancelled');
        current = {request: request, source: source, mode: request.mode, plan: null};
        modeBox.hidden = !request.allowShift;
        shiftBox.checked = request.mode === 'shift';
        onlyBtn.hidden = !request.allowOnly;
        onlyBtn.textContent = request.changes.length > 1 ? i18n.onlyMany : i18n.onlyOne;
        body.replaceChildren();
        if (!request.skipWhenSimple && !request.applyWhenSimple) show();
        preview();
    }

    function cancel() {
        if (!applying) answer('cancelled');
    }

    /* Keep Tab and Shift+Tab inside the dialog. */
    dialog.addEventListener('keydown', function (e) {
        if (e.key !== 'Tab') return;
        var items = focusables(dialog);
        if (!items.length) { e.preventDefault(); return; }
        var first = items[0];
        var last = items[items.length - 1];
        var active = document.activeElement;
        var inside = dialog.contains(active) && items.indexOf(active) !== -1;
        if (e.shiftKey && (active === first || !inside)) {
            e.preventDefault();
            last.focus();
        } else if (!e.shiftKey && (active === last || !inside)) {
            e.preventDefault();
            first.focus();
        }
    });
    /* Escape (the dialog's cancel event) cancels like the Cancel button. */
    dialog.addEventListener('cancel', function (e) {
        e.preventDefault();
        cancel();
    });
    /* Closed some other way (a second Escape the browser handles itself): still answer,
       unless dates are being saved (their answer comes when the server replies). */
    dialog.addEventListener('close', function () {
        if (ownCloses > 0) { ownCloses--; return; }
        if (current && !applying) answer('cancelled');
    });
    dialog.addEventListener('click', function (e) {
        if (e.target.closest('[data-sp-rsp-cancel]')) { cancel(); return; }
        if (e.target.closest('[data-sp-rsp-only]')) { if (!isOff(onlyBtn)) answer('only'); return; }
        if (e.target.closest('[data-sp-rsp-apply]')) { if (!isOff(applyBtn)) apply(); }
    });
    shiftBox.addEventListener('change', function () {
        if (!current) return;
        if (applying) { shiftBox.checked = current.mode === 'shift'; return; }
        current.mode = shiftBox.checked ? 'shift' : 'push';
        preview();
    });

    return {open: open};
}

/* The changes and mode of a data-sp-reschedule button. Nothing else is taken from the
   attribute: such a button always shows the plan before anything is written. */
function parseTrigger(button) {
    var data;
    try {
        data = JSON.parse(button.getAttribute('data-sp-reschedule') || '{}');
    } catch (_e) {
        data = {};
    }
    return {changes: data && data.changes, mode: data && data.mode};
}

export function initReschedulePreview() {
    var dialog = document.querySelector('[data-sp-rsp-dialog]');
    if (!dialog || typeof dialog.showModal !== 'function') return;
    var api = createDialog(dialog);
    /* lib/reschedule.js asks the dialog only once it is ready. */
    dialog.setAttribute('data-sp-rsp-ready', '');

    document.addEventListener(REQUEST_EVENT, function (e) {
        var request = normalizeRequest(e.detail);
        if (!request) { reply(e.target, 'cancelled'); return; }
        api.open(e.target, request);
    });

    /* "Fix dates" and other plain buttons: open the dialog, reload once applied. */
    document.addEventListener('click', function (e) {
        var button = e.target.closest('[data-sp-reschedule]');
        if (!button) return;
        e.preventDefault();
        button.addEventListener(RESULT_EVENT, function (ev) {
            if (ev.detail && ev.detail.action === 'applied') reloadWithNotice(savedNotice(ev.detail));
        }, {once: true});
        button.dispatchEvent(new CustomEvent(REQUEST_EVENT, {bubbles: true, detail: parseTrigger(button)}));
    });
}
