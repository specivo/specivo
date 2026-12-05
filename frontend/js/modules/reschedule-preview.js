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

   The answer is `sp:reschedule-result` on the same element, detail
   {action, mode, plan}: 'applied' (the plan was written), 'only' (the
   person chose to change only the requested issues: the page saves them
   itself), 'simple' (see skipWhenSimple) or 'cancelled'. Focus returns to
   the element. lib/reschedule.js wraps this in a promise.

   A button with data-sp-reschedule='{"changes": [...]}' (the conflict
   notice's "Fix dates") opens the dialog and reloads the page once applied.

   The plan is HTML rendered by the server (/partials/scheduling/preview/):
   it names only issues the reader may see, escaped. Applying posts to
   /api/v1/scheduling/apply/ with the plan's token through spFetch (CSRF);
   "Dates changed meanwhile" (409 plan_changed) and a newly blocked cascade
   (403 cascade_blocked) show a message and a fresh preview. */
import {apiErrorMessage} from '../lib/api-error';
import {readI18n} from '../components/header-timer';
import {REQUEST_EVENT, RESULT_EVENT} from '../lib/reschedule';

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

function createDialog(dialog) {
    var i18n = readI18n(dialog, {});
    var status = dialog.querySelector('[data-sp-rsp-status]');
    var body = dialog.querySelector('[data-sp-rsp-body]');
    var applyBtn = dialog.querySelector('[data-sp-rsp-apply]');
    var onlyBtn = dialog.querySelector('[data-sp-rsp-only]');
    var modeBox = dialog.querySelector('[data-sp-rsp-mode]');
    var shiftBox = dialog.querySelector('[data-sp-rsp-shift]');
    var title = dialog.querySelector('#sp-rsp-title');

    var current = null;   // {request, source, mode, plan}
    var seq = 0;
    var busy = false;

    function say(text) {
        status.textContent = text || '';
        status.hidden = !text;
    }

    function planInfo() {
        var root = body.querySelector('[data-sp-rsp-plan]');
        if (!root) return null;
        return {
            token: root.getAttribute('data-plan-token') || '',
            applicable: root.getAttribute('data-applicable') === 'true',
            simple: root.getAttribute('data-simple') === 'true',
            applyLabel: root.getAttribute('data-apply-label') || i18n.applyLabel
        };
    }

    function syncButtons() {
        var info = current && current.plan;
        applyBtn.disabled = busy || !info || !info.applicable;
        applyBtn.textContent = info ? info.applyLabel : i18n.applyLabel;
        onlyBtn.disabled = busy;
    }

    function answer(action) {
        if (!current) return;
        var done = current;
        current = null;
        if (dialog.open) dialog.close();
        body.replaceChildren();
        say('');
        var target = done.source && done.source.isConnected ? done.source : null;
        if (target && typeof target.focus === 'function') target.focus();
        (target || document).dispatchEvent(new CustomEvent(RESULT_EVENT, {
            bubbles: false,
            detail: {action: action, mode: done.mode, plan: done.plan}
        }));
    }

    /* Open the dialog with focus on its title (announced by its name); once open, only take focus
       back when it fell out of the dialog (a button that had it got disabled while busy). */
    function show() {
        if (!dialog.open) {
            dialog.showModal();
            title.focus();
        } else if (!dialog.contains(document.activeElement) || document.activeElement.disabled) {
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
        if (!res.ok) return {error: (await readError(res, i18n.failed)).message};
        return {html: await res.text()};
    }

    /* Put the plan (or the error) in the dialog. */
    function render(result, keep) {
        if (result.error) {
            body.replaceChildren();
            say(result.error);
            return;
        }
        /* Our own server's fragment, every value escaped by Jinja; a template parses it without running anything. */
        var tpl = document.createElement('template');
        tpl.innerHTML = result.html;
        body.replaceChildren(tpl.content);
        current.plan = planInfo();
        say(keep || '');
    }

    /* Ask the server for the plan and show it; *keep* is a message that stays shown. */
    async function preview(keep) {
        var mine = ++seq;
        busy = true;
        current.plan = null;
        syncButtons();
        say(keep || i18n.loading);
        var result = await fetchPlan();
        if (!current || mine !== seq) return;
        busy = false;
        render(result, keep);
        syncButtons();
        var simple = !dialog.open && current.plan && current.plan.simple;
        if (simple && current.request.applyWhenSimple) { await apply(); return; }
        if (simple && current.request.skipWhenSimple) { answer('simple'); return; }
        show();
    }

    async function apply() {
        if (!current || !current.plan || busy) return;
        busy = true;
        syncButtons();
        say(i18n.applying);
        var options = postOptions('application/json', payload({plan_token: current.plan.token}));
        var res = await attempt(function () { return spFetch('/api/v1/scheduling/apply/', options); });
        if (!current) return;
        busy = false;
        if (res && res.ok) { answer('applied'); return; }
        var err = res ? await readError(res, i18n.applyFailed) : {code: '', message: i18n.applyFailed};
        if (!current) return;
        if (err.code === 'plan_changed') { await preview(i18n.changed); return; }
        if (err.code === 'cascade_blocked') { await preview(i18n.blocked); return; }
        say(res && res.status === 429 ? i18n.rateLimited : err.message);
        syncButtons();
        show();
    }

    function open(source, request) {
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
        answer('cancelled');
    });
    /* Closed some other way (a second Escape the browser handles itself): still answer. */
    dialog.addEventListener('close', function () {
        if (current) answer('cancelled');
    });
    dialog.addEventListener('click', function (e) {
        if (e.target.closest('[data-sp-rsp-cancel]')) { answer('cancelled'); return; }
        if (e.target.closest('[data-sp-rsp-only]')) { if (!busy) answer('only'); return; }
        if (e.target.closest('[data-sp-rsp-apply]')) { apply(); }
    });
    shiftBox.addEventListener('change', function () {
        if (!current) return;
        current.mode = shiftBox.checked ? 'shift' : 'push';
        preview();
    });

    return {open: open};
}

function parseTrigger(button) {
    try {
        return JSON.parse(button.getAttribute('data-sp-reschedule') || '{}');
    } catch (_e) {
        return {};
    }
}

export function initReschedulePreview() {
    var dialog = document.querySelector('[data-sp-rsp-dialog]');
    if (!dialog || typeof dialog.showModal !== 'function') return;
    var api = createDialog(dialog);

    document.addEventListener(REQUEST_EVENT, function (e) {
        var request = normalizeRequest(e.detail);
        if (!request) return;
        api.open(e.target, request);
    });

    /* "Fix dates" and other plain buttons: open the dialog, reload once applied. */
    document.addEventListener('click', function (e) {
        var button = e.target.closest('[data-sp-reschedule]');
        if (!button) return;
        e.preventDefault();
        button.addEventListener(RESULT_EVENT, function (ev) {
            if (ev.detail && ev.detail.action === 'applied') window.location.reload();
        }, {once: true});
        button.dispatchEvent(new CustomEvent(REQUEST_EVENT, {bubbles: true, detail: parseTrigger(button)}));
    });
}
