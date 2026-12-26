/* Rescheduling on the timeline: one change through the shared preview dialog, then the page again.

   Drag (timeline-drag.js), the bar stand-ins and the table's rows and "Edit
   dates" buttons (timeline-keys.js) all end here: the change goes to the
   reschedule preview dialog (modules/reschedule-preview.js in app.js, through
   lib/reschedule.js), which previews it with its cascade and applies it with
   the plan token. Nothing writes dates from the timeline itself.

   Afterwards the chart is read again (keeping the span the user is looking
   at) and the table under it is replaced by the server's fresh one (the page
   answers a request that targets the table with that section alone); the
   outcome is said in the page's live region and, when nothing was saved
   because the issue had changed meanwhile, in a visible notice too. */

import { requestReschedule } from '../lib/reschedule';
import { fill } from './timeline-layout';

const TABLE_ID = 'sp-tl-table-section';

/** The message *name* of the chart element (data-msg-*). */
function msg(controller, name) {
    return controller.el.getAttribute(`data-msg-${name}`) || '';
}

/** Read *text* out in the page's polite live region (index.html), even when it is the same as before. */
export function announce(text) {
    const live = document.getElementById('sp-tl-status');
    if (!live || !text) return;
    live.textContent = '';
    requestAnimationFrame(() => { live.textContent = text; });
}

/**
 * Where the focus goes when what opened a change is gone after the refresh (the issue left the
 * filtered rows): the table's current row, else its heading. Only when the focus was lost.
 */
export function keepFocus() {
    if (document.activeElement && document.activeElement !== document.body) return;
    const target = document.querySelector('#sp-tl-table-section tr[data-testid="tl-row"][tabindex="0"]')
        || document.getElementById('sp-tl-table-h');
    if (target) target.focus();
}

/** Show *text* in the chart's notice (hidden when empty). */
export function showNotice(controller, text) {
    const notice = controller.el.querySelector('[data-tl-drag-notice]');
    if (!notice) return;
    notice.textContent = text || '';
    notice.hidden = !text;
}

/** The table section as the server renders it now; null when it could not be read. */
async function readTable() {
    try {
        const response = await spFetch(window.location.href, {
            headers: { Accept: 'text/html', 'HX-Request': 'true', 'HX-Target': TABLE_ID },
            credentials: 'same-origin',
        });
        // A redirect is the login page: the session ended.
        if (!response.ok || response.redirected) return null;
        const template = document.createElement('template');
        // Our own server's table section, every value escaped by Jinja; a template runs nothing.
        template.innerHTML = await response.text();
        return template.content;
    } catch (_e) {
        return null;
    }
}

/** Replace the table under the chart with the server's fresh one (dates, markers and links). */
async function refreshTable() {
    // A grouping or filter swapped in meanwhile (htmx) brought its own, newer table: keep that one.
    const url = window.location.href;
    const body = document.getElementById('sp-timeline');
    const fresh = await readTable();
    if (window.location.href !== url || document.getElementById('sp-timeline') !== body) return;
    const table = fresh && fresh.getElementById(TABLE_ID);
    const current = document.getElementById(TABLE_ID);
    if (table && current) {
        // Keep the sideways scroll, so a change made from the Edit dates column leaves the view where it was.
        const wrap = current.querySelector('.sp-tl-table-wrap');
        const left = wrap ? wrap.scrollLeft : 0;
        current.replaceWith(table);
        const freshWrap = table.querySelector('.sp-tl-table-wrap');
        if (freshWrap && left) freshWrap.scrollLeft = left;
    }
    document.dispatchEvent(new CustomEvent('sp:timeline-table'));
}

/** Read the chart and the table again; the chart keeps the span shown. */
export async function refresh(controller) {
    await Promise.all([controller.reload({ keepView: true }), refreshTable()]);
}

/**
 * Preview *change* ({issue, start_date?, due_date?, lock_version}) in the shared dialog, from
 * *source* (where the focus returns), and bring the page up to date when it was applied or the issue
 * changed meanwhile. Resolves with the dialog's action ('applied', 'changed', 'cancelled' …).
 */
export async function reschedule(controller, source, change) {
    showNotice(controller, '');
    const result = await requestReschedule(source, { changes: [change], mode: 'push', allowShift: true });
    const action = result && result.action;
    if (action === 'applied') {
        await refresh(controller);
        announce(msg(controller, 'saved'));
    } else if (action === 'changed') {
        await refresh(controller);
        const text = fill(msg(controller, 'changed'), { ref: change.issue });
        showNotice(controller, text);
        announce(text);
    } else if (action === 'simple' || action === 'only') {
        // No working dialog on the page: the timeline never saves dates by itself.
        showNotice(controller, msg(controller, 'unsaved'));
        announce(msg(controller, 'unsaved'));
    }
    return action || 'cancelled';
}
