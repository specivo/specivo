/* Rescheduling on the timeline without a pointer: bar stand-ins, table rows and the date form.

   - Bar stand-ins: one button per mark in the chart's overlay, over its bar
     (the focus ring shows on the chart), in a vertical toolbar with a roving
     tabindex: one Tab stop for the chart, the arrow keys, Home and End move
     between bars (a bar outside the visible span is panned into view), and
     Enter or Space opens the date form. They take no pointer events, so the
     chart under them keeps its hover and clicks.
   - The table under the chart: the rows have a roving tabindex too (arrow
     keys, Home, End), Enter on a row opens its date form, and every row the
     reader may move has an "Edit dates" button, the way on phones and the
     single-pointer alternative to dragging.
   - The date form (pages/timeline/_date_form.html) is read from the server
     each time it opens, so it starts from the issue's current dates and
     lock_version, and a row the reader may not move gets the reason instead.
     Submitting checks the dates and opens the shared reschedule preview with
     the dates that changed (timeline-reschedule.js); nothing is saved
     before the person applies there.

   After the dialog closes the focus goes back to what opened it (found again
   by issue key when the table was replaced). */

import { rowDates } from './timeline-chart';
import { dayMs, fill, xOf } from './timeline-layout';
import { formChange, lockedReason } from './timeline-drag-rules';
import { announce, keepFocus, reschedule, showNotice } from './timeline-reschedule';

const TABLE_ROWS = '#sp-tl-table-section tr[data-testid="tl-row"][tabindex]';
const NAV_KEYS = ['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Home', 'End'];
/* Below the tablet breakpoint the table comes first on screen (CSS order) but after the chart in
   the DOM: the stand-ins leave the Tab order there, so Tab follows what is seen. The table's rows
   and Edit dates cover the keyboard at that width. */
const NARROW = '(max-width: 768px)';

/** The mounted controllers (one per chart element), for the table and the form. */
const controllers = new Map();
/** Charts whose dataZoom we follow. */
const followed = new WeakSet();
/** The open date form: {ref, opener (what to focus after), kind ('edit', 'row', 'proxy')}. */
let form = null;

function controller() {
    for (const [el, ctrl] of controllers) {
        if (document.body.contains(el)) return ctrl;
        controllers.delete(el);
    }
    return null;
}

// ---------------------------------------------------------------------------
// Roving tabindex
// ---------------------------------------------------------------------------

/** The item *key* moves to from *current* among *items*; null for another key. */
export function nextItem(items, current, key) {
    const index = items.indexOf(current);
    if (key === 'Home') return items[0] || null;
    if (key === 'End') return items[items.length - 1] || null;
    if (key === 'ArrowDown' || key === 'ArrowRight') return items[Math.min(items.length - 1, index + 1)] || null;
    if (key === 'ArrowUp' || key === 'ArrowLeft') return items[Math.max(0, index - 1)] || null;
    return null;
}

/** Make *item* the one Tab stop among *items*. */
function rove(items, item) {
    items.forEach((el) => el.setAttribute('tabindex', el === item ? '0' : '-1'));
}

/** Keep one table row in the Tab order: the one used last, else the first. */
function resetRows() {
    const rows = Array.from(document.querySelectorAll(TABLE_ROWS));
    if (!rows.length) return;
    rove(rows, rows.find((row) => row.getAttribute('tabindex') === '0') || rows[0]);
}

// ---------------------------------------------------------------------------
// Bar stand-ins
// ---------------------------------------------------------------------------

/** What a stand-in says: key, title, dates, and how to change them or why it cannot. */
function proxyLabel(ctrl, row) {
    const state = ctrl.state;
    const own = (name) => ctrl.el.getAttribute(`data-msg-${name}`) || '';
    const reason = lockedReason(row);
    const tail = reason === '' ? own('proxy-edit') : reason === 'parent' ? state.text.msg('derived') : own(`locked-${reason}`);
    return `${fill(own('proxy'), { ref: row.ref, title: row.title, dates: rowDates(state.text.msg, row).join('. ') })} ${tail}`.trim();
}

function toolbarOf(ctrl) {
    const overlay = ctrl.el.querySelector('[data-tl-overlay]');
    if (!overlay) return null;
    let bar = overlay.querySelector('[data-tl-proxies]');
    if (!bar) {
        bar = document.createElement('div');
        bar.className = 'sp-tl-proxies';
        bar.setAttribute('role', 'toolbar');
        bar.setAttribute('aria-orientation', 'vertical');
        bar.setAttribute('aria-label', ctrl.el.getAttribute('data-msg-proxies') || '');
        bar.setAttribute('data-tl-proxies', '');
        bar.addEventListener('keydown', (e) => onProxyKey(ctrl, e));
        bar.addEventListener('click', (e) => onProxyClick(e));
        bar.addEventListener('focusin', (e) => onProxyFocus(ctrl, e));
        overlay.append(bar);
    }
    return bar;
}

/** The pixel band of each lane: its centre and height, from the category axis. */
function laneGeometry(chart, lanes) {
    const y0 = chart.convertToPixel({ yAxisIndex: 0 }, 0);
    const y1 = lanes > 1 ? chart.convertToPixel({ yAxisIndex: 0 }, 1) : NaN;
    const band = Number.isFinite(y1) ? Math.abs(y1 - y0) : 30;
    return (lane) => ({ centre: chart.convertToPixel({ yAxisIndex: 0 }, lane), band });
}

/** Put a stand-in over each mark (kept by issue key, so a focused one stays). */
function placeProxies(ctrl) {
    const state = ctrl.state;
    const bar = toolbarOf(ctrl);
    const view = ctrl.view();
    if (!bar || !view || !state.chart || !state.model) return;
    const lane = laneGeometry(state.chart, state.model.lanes.length);
    const keep = new Set();
    let index = 0;
    // Re-sorting moves nodes, and a moved node loses the focus: give it back afterwards.
    const focused = bar.contains(document.activeElement) ? document.activeElement : null;
    const xIn = (ms) => Math.min(view.left + view.width, Math.max(view.left, xOf(ms, view)));
    state.model.marks.forEach((entry) => {
        const ref = entry.row.ref;
        keep.add(ref);
        let button = bar.querySelector(`[data-tl-proxy="${CSS.escape(ref)}"]`);
        if (!button) {
            button = document.createElement('button');
            button.type = 'button';
            button.className = 'sp-tl-proxy';
            button.setAttribute('tabindex', '-1');
            button.setAttribute('data-tl-proxy', ref);
            button.setAttribute('data-testid', 'tl-proxy');
        }
        // In lane order; a button already in place is not moved (moving it would drop its focus).
        if (bar.children[index] !== button) bar.insertBefore(button, bar.children[index] || null);
        index += 1;
        const { centre, band } = lane(entry.lane);
        const left = xIn(entry.mark.start);
        const width = Math.max(10, xIn(entry.mark.end) - left);
        Object.assign(button.style, { left: `${left}px`, top: `${centre - band * 0.35}px`, width: `${width}px`, height: `${band * 0.7}px` });
        button.setAttribute('aria-label', proxyLabel(ctrl, entry.row));
    });
    bar.querySelectorAll('[data-tl-proxy]').forEach((button) => {
        if (!keep.has(button.getAttribute('data-tl-proxy'))) button.remove();
    });
    if (focused && focused.isConnected && document.activeElement !== focused) focused.focus({ preventScroll: true });
    const items = Array.from(bar.querySelectorAll('[data-tl-proxy]'));
    if (window.matchMedia && window.matchMedia(NARROW).matches) {
        items.forEach((b) => b.setAttribute('tabindex', '-1'));
        return;
    }
    rove(items, items.find((b) => b.getAttribute('tabindex') === '0') || items[0]);
}

function onProxyKey(ctrl, event) {
    if (!NAV_KEYS.includes(event.key)) return;
    const items = Array.from(event.currentTarget.querySelectorAll('[data-tl-proxy]'));
    const next = nextItem(items, event.target, event.key);
    if (!next) return;
    event.preventDefault();
    rove(items, next);
    next.focus();
}

function onProxyClick(event) {
    const button = event.target instanceof Element ? event.target.closest('[data-tl-proxy]') : null;
    if (button) openForm(button.getAttribute('data-tl-proxy'), 'proxy');
}

/** A focused stand-in whose bar is outside the visible span: pan the chart to it. */
function onProxyFocus(ctrl, event) {
    const button = event.target instanceof Element ? event.target.closest('[data-tl-proxy]') : null;
    const state = ctrl.state;
    const entry = button && state.model && state.model.marks.find((m) => m.row.ref === button.getAttribute('data-tl-proxy'));
    const view = ctrl.view();
    if (!entry || !view || !state.chart) return;
    rove(Array.from(event.currentTarget.querySelectorAll('[data-tl-proxy]')), button);
    if (entry.mark.end > view.start && entry.mark.start < view.end) return;
    const span = view.end - view.start;
    const middle = (entry.mark.start + entry.mark.end) / 2;
    state.chart.dispatchAction({ type: 'dataZoom', dataZoomIndex: 0, startValue: middle - span / 2, endValue: middle + span / 2 });
}

// ---------------------------------------------------------------------------
// The table
// ---------------------------------------------------------------------------

function onTableKey(event) {
    const row = event.target instanceof Element && event.target.matches(TABLE_ROWS) ? event.target : null;
    if (!row) return;
    if (event.key === 'Enter') {
        event.preventDefault();
        openForm(row.getAttribute('data-ref'), 'row');
        return;
    }
    if (!['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return;
    const rows = Array.from(document.querySelectorAll(TABLE_ROWS));
    const next = nextItem(rows, row, event.key);
    if (!next) return;
    event.preventDefault();
    rove(rows, next);
    next.focus();
}

/** Focus inside a row (its link or button) makes it the row Tab comes back to. */
function onTableFocus(event) {
    const row = event.target instanceof Element ? event.target.closest(TABLE_ROWS) : null;
    if (row) rove(Array.from(document.querySelectorAll(TABLE_ROWS)), row);
}

function onEditClick(event) {
    const button = event.target instanceof Element ? event.target.closest('[data-sp-tl-edit]') : null;
    if (!button) return;
    event.preventDefault();
    openForm(button.getAttribute('data-sp-tl-edit'), 'edit');
}

// ---------------------------------------------------------------------------
// The date form
// ---------------------------------------------------------------------------

function dialogEl() {
    const dialog = document.querySelector('[data-sp-tl-dates]');
    return dialog && typeof dialog.showModal === 'function' ? dialog : null;
}

/** What opened the form for *ref*, found again (the table may have been replaced meanwhile). */
function openerOf(ref, kind) {
    const key = CSS.escape(ref);
    if (kind === 'proxy') return document.querySelector(`[data-tl-proxy="${key}"]`);
    if (kind === 'row') return document.querySelector(`#sp-tl-table-section tr[data-ref="${key}"]`);
    return document.querySelector(`[data-sp-tl-edit="${key}"]`) || document.querySelector(`#sp-tl-table-section tr[data-ref="${key}"]`);
}

async function readForm(dialog, ref) {
    try {
        const response = await spFetch(`${dialog.getAttribute('data-endpoint')}${encodeURIComponent(ref)}/`, {
            headers: { Accept: 'text/html' },
            credentials: 'same-origin',
            // A hung request must not block every other form (openForm waits for this one).
            signal: AbortSignal.timeout(15000),
        });
        // 403 carries the reason a row cannot move; a redirect is the login page.
        if (response.redirected || (response.status !== 200 && response.status !== 403)) return null;
        return await response.text();
    } catch (_e) {
        return null;
    }
}

/** Open the date form of issue *ref*; *kind* says what opened it (where the focus returns). */
export async function openForm(ref, kind) {
    const dialog = dialogEl();
    if (!dialog || dialog.open || form) return;
    form = { ref, kind };
    // Busy while the form is read: a screen reader says so, and a repeat press is visibly ignored.
    const opener = openerOf(ref, kind);
    if (opener) opener.setAttribute('aria-busy', 'true');
    const html = await readForm(dialog, ref);
    if (opener) opener.removeAttribute('aria-busy');
    // Another dialog (a drag's preview) opened while the form was read: this one is no longer wanted.
    if (document.querySelector('dialog[open]')) {
        form = null;
        return;
    }
    const ctrl = controller();
    if (html === null) {
        form = null;
        const failed = dialog.getAttribute('data-msg-failed') || '';
        if (ctrl) showNotice(ctrl, failed);
        announce(failed);
        return;
    }
    // Our own server's fragment, every value escaped by Jinja; a template runs nothing.
    const template = document.createElement('template');
    template.innerHTML = html;
    dialog.replaceChildren(template.content);
    dialog.showModal();
    const first = dialog.querySelector('input[type="date"]') || dialog.querySelector('#sp-tl-dates-title');
    if (first) first.focus();
}

/**
 * Show error *name* under the fields; *field* is the one in error (marked invalid and focused, so its
 * description is read out). With *focus* and no field in error ("change a date first"), *focus* only
 * takes the focus. When the focus is already there, nothing would be read: the alert says it.
 */
function showError(dialog, name, field, focus = field) {
    const out = dialog.querySelector('[data-sp-tl-dates-error]');
    const alert = dialog.querySelector('[data-sp-tl-dates-alert]');
    const text = name ? dialog.getAttribute(`data-msg-${name}`) || '' : '';
    if (out) out.textContent = text;
    dialog.querySelectorAll('input[type="date"]').forEach((input) => {
        if (text && input === field) input.setAttribute('aria-invalid', 'true');
        else input.removeAttribute('aria-invalid');
    });
    if (alert) alert.textContent = '';
    if (!text || !focus) return;
    if (focus === document.activeElement) {
        if (alert) requestAnimationFrame(() => { alert.textContent = text; });
    } else {
        focus.focus();
    }
}

/** The field an error is about: the due date for an order, else the first one in error. */
function fieldOf(dialog, error, original) {
    const start = dialog.querySelector('[name="start_date"]');
    const due = dialog.querySelector('[name="due_date"]');
    if (error === 'order') return due;
    if (error === 'required') return original.start && !start.value ? start : due;
    if (error === 'invalid') return start.value && Number.isNaN(dayMs(start.value)) ? start : due;
    return null; // 'unchanged': no field is wrong
}

async function onSubmit(event) {
    const element = event.target;
    if (!(element instanceof HTMLFormElement) || !element.matches('[data-sp-tl-dates-form]')) return;
    event.preventDefault();
    const dialog = element.closest('[data-sp-tl-dates]');
    const submit = element.querySelector('[type="submit"]');
    if (!dialog || !submit || submit.getAttribute('aria-disabled') === 'true') return;
    const original = { start: element.getAttribute('data-start') || '', due: element.getAttribute('data-due') || '' };
    const row = { ref: element.getAttribute('data-ref'), lock_version: Number(element.getAttribute('data-lock')) };
    const values = { start: element.elements.namedItem('start_date').value, due: element.elements.namedItem('due_date').value };
    const checked = formChange(row, original, values);
    if (checked.error) {
        const field = fieldOf(dialog, checked.error, original);
        showError(dialog, checked.error, field, field || dialog.querySelector('[name="start_date"]'));
        return;
    }
    showError(dialog, '');
    const ctrl = controller();
    if (!ctrl) return;
    submit.setAttribute('aria-disabled', 'true');
    let action;
    try {
        action = await reschedule(ctrl, submit, checked.change);
    } finally {
        submit.setAttribute('aria-disabled', 'false');
    }
    // Saved, or the issue changed meanwhile (its form is stale): back to the page. Cancelled: stay.
    // reschedule() announced the outcome in #sp-tl-status, outside this modal: the write lands in
    // the next frame, after this close() makes the page live again. Keep no await before close().
    if (action !== 'cancelled' && dialog.open) dialog.close();
}

function onDialogClick(event) {
    const close = event.target instanceof Element ? event.target.closest('[data-sp-tl-dates-close]') : null;
    const dialog = close && close.closest('[data-sp-tl-dates]');
    if (dialog && dialog.open) dialog.close();
}

/** The form closed (Cancel, Escape or after the preview): empty it and focus what opened it. */
function onDialogClose(event) {
    const dialog = event.target;
    if (!(dialog instanceof Element) || !dialog.matches('[data-sp-tl-dates]')) return;
    const done = form;
    form = null;
    dialog.replaceChildren();
    const opener = done && openerOf(done.ref, done.kind);
    if (opener) opener.focus();
    else keepFocus();
}

// ---------------------------------------------------------------------------
// Wiring
// ---------------------------------------------------------------------------

function follow(ctrl) {
    const chart = ctrl.state.chart;
    if (!chart || followed.has(chart)) return;
    followed.add(chart);
    let frame = 0;
    chart.on('datazoom', () => {
        if (frame) return;
        frame = requestAnimationFrame(() => {
            frame = 0;
            placeProxies(ctrl);
        });
    });
}

/** Keyboard and form rescheduling on every timeline of the page (*api*: window.spTimeline). */
export function initTimelineKeys(api) {
    if (!api || typeof api.onTimeline !== 'function') return;
    api.onTimeline((ctrl, event) => {
        if (!ctrl.el.hasAttribute('data-reschedule')) return;
        controllers.set(ctrl.el, ctrl);
        if (event !== 'draw') return;
        follow(ctrl);
        placeProxies(ctrl);
    });
    document.addEventListener('click', onEditClick);
    document.addEventListener('click', onDialogClick);
    document.addEventListener('keydown', onTableKey);
    document.addEventListener('focusin', onTableFocus);
    document.addEventListener('submit', onSubmit);
    // A dialog's close event does not bubble: listen in the capture phase.
    document.addEventListener('close', onDialogClose, true);
    document.addEventListener('sp:timeline-table', resetRows);
    document.body.addEventListener('htmx:afterSettle', resetRows);
    resetRows();
}
