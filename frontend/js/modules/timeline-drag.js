/* Drag to reschedule on the project timeline: move a bar, or drag one of its ends.

   Pointer events on the chart's own SVG: each mark's element carries
   ecmeta_sp_mark (kind) and ecmeta_sp_ref (issue key), so a press is mapped
   to its row without hit-testing. A press on a mark the reader may move is
   kept from ECharts (captured on the canvas and not passed on): the inside
   dataZoom would pan, and zrender would start a click. A press that does not
   travel DRAG_THRESHOLD_PX is a click and opens the issue, as before.

   While dragging, a ghost (a DOM box in the page's overlay, snapped to whole
   days, labelled with the new dates) shows the result, requestAnimationFrame
   throttles it, and the chart holds resize and theme redraws (setBusy).
   Escape or a lost pointer cancels. On drop the change goes through the
   shared preview dialog (timeline-reschedule.js): only the dates that
   changed are sent, with the row's lock_version. The bar itself never moves
   before the server has the new dates; cancelling just takes the ghost away.

   Drag is on only on wide screens with a fine pointer (DRAG_MEDIA); on
   tablets and phones the chart stays read-only and the table's "Edit dates"
   and the bar stand-ins (timeline-keys.js) remain. Parents, closed issues and
   rows without edit rights do not drag; their tooltip says why
   (timeline-chart.js). The pure rules are timeline-drag-rules.js. */

import { MILESTONE, dayDelta, fill, xOf } from './timeline-layout';
import { formatDay } from './timeline-chart';
import * as rules from './timeline-drag-rules';
import { keepFocus, reschedule } from './timeline-reschedule';

/** Where dragging is on: wider than a tablet, with a mouse or a pen somewhere. */
export const DRAG_MEDIA = '(min-width: 769px) and (any-pointer: fine)';

/** SVG mark kinds that stand for a row's mark, and the kind of the mark itself. */
const ROW_PART = { bar: 'bar', progress: 'bar', milestone: 'milestone', open: 'open', 'open-end': 'open' };

/** The drag of each mounted chart element: its context (see attach()). */
const contexts = new WeakMap();
/** The context of the last press, for Escape (one pointer drags at a time). */
let active = null;

function dragOn() {
    return Boolean(window.matchMedia && window.matchMedia(DRAG_MEDIA).matches);
}

function markElement(canvas, kind, ref) {
    return canvas.querySelector(`[ecmeta_sp_mark="${kind}"][ecmeta_sp_ref="${CSS.escape(ref)}"]`);
}

/** The row, its mark and its SVG element under *target*, when it may be dragged; else null. */
function hitOf(ctx, target) {
    const model = ctx.controller.state.model;
    const node = target instanceof Element ? target.closest('[ecmeta_sp_ref]') : null;
    if (!node || !model || !ctx.canvas.contains(node)) return null;
    const part = ROW_PART[node.getAttribute('ecmeta_sp_mark')];
    const ref = node.getAttribute('ecmeta_sp_ref');
    const row = part && model.byRef.get(ref);
    if (!row || !rules.canDrag(row)) return null;
    const entry = model.marks.find((m) => m.row.ref === ref);
    const el = markElement(ctx.canvas, part, ref) || node;
    return entry ? { row, entry, el } : null;
}

// ---------------------------------------------------------------------------
// The ghost
// ---------------------------------------------------------------------------

function ghostLabel(ctx, dates) {
    const { msg } = ctx.controller.state.text;
    const part = (name, iso) => fill(msg(name), { date: formatDay(Date.parse(`${iso}T00:00:00Z`)) });
    return [dates.start ? part('start', dates.start) : '', dates.due ? part('due', dates.due) : ''].filter(Boolean).join(' · ');
}

function showGhost(ctx) {
    // While the dialog is open the drag is over but its ghost stays (held).
    const drag = ctx.drag || ctx.held;
    if (!drag || !ctx.overlay) return;
    if (!ctx.ghost) {
        ctx.ghost = document.createElement('div');
        ctx.ghost.className = 'sp-tl-ghost';
        ctx.ghost.setAttribute('aria-hidden', 'true');
        ctx.ghost.setAttribute('data-testid', 'tl-ghost');
        ctx.ghostText = document.createElement('span');
        ctx.ghostText.className = 'sp-tl-ghost-label';
        ctx.ghost.append(ctx.ghostText);
        ctx.overlay.append(ctx.ghost);
    }
    const span = rules.ghostSpan(drag.dates, ctx.controller.state.model.todayMs);
    if (!span) return;
    const canvasBox = ctx.canvas.getBoundingClientRect();
    const left = xOf(span.start, drag.view);
    const width = Math.max(4, xOf(span.end, drag.view) - left);
    Object.assign(ctx.ghost.style, {
        left: `${left}px`,
        top: `${drag.box.top - canvasBox.top}px`,
        width: `${width}px`,
        height: `${drag.box.height}px`,
    });
    ctx.ghost.classList.toggle('sp-tl-ghost-milestone', span.kind === MILESTONE);
    ctx.ghost.setAttribute('data-start', drag.dates.start);
    ctx.ghost.setAttribute('data-due', drag.dates.due);
    ctx.ghostText.textContent = ghostLabel(ctx, drag.dates);
}

function removeGhost(ctx) {
    if (ctx.ghost) ctx.ghost.remove();
    ctx.ghost = null;
    ctx.ghostText = null;
}

// ---------------------------------------------------------------------------
// Pointer
// ---------------------------------------------------------------------------

function onPointerDown(ctx, event) {
    // A click this press would follow: never one from an earlier press that got no click.
    ctx.clickRef = '';
    if (event.button !== 0 || event.pointerType === 'touch' || ctx.pending || !ctx.controller.state.dragOn) return;
    const hit = hitOf(ctx, event.target);
    const view = hit && ctx.controller.view();
    if (!hit || !view) return;
    // Ours: ECharts never sees the press (no pan, no zrender click), and no text gets selected.
    event.stopPropagation();
    event.preventDefault();
    const box = hit.el.getBoundingClientRect();
    ctx.drag = {
        row: hit.row,
        op: rules.operationAt(hit.entry.mark.kind, event.clientX, box.left, box.right),
        pointerId: event.pointerId,
        x0: event.clientX,
        y0: event.clientY,
        view,
        box,
        days: 0,
        moved: false,
        dates: { start: hit.row.start, due: hit.row.due },
    };
    active = ctx;
    ctx.canvas.setPointerCapture(event.pointerId);
}

function startMoving(ctx) {
    ctx.drag.moved = true;
    ctx.controller.setBusy(true);
    const chart = ctx.controller.state.chart;
    if (chart) {
        chart.dispatchAction({ type: 'hideTip' });
        chart.getZr().setCursorStyle(ctx.drag.op === rules.MOVE ? 'grabbing' : 'ew-resize');
    }
    ctx.canvas.classList.add('sp-tl-dragging');
}

function onPointerMove(ctx, event) {
    const drag = ctx.drag;
    if (!drag || event.pointerId !== drag.pointerId) return;
    event.stopPropagation();
    const dx = event.clientX - drag.x0;
    // Travelled up or down but not sideways: no click any more (and no drag yet).
    if (Math.abs(event.clientY - drag.y0) >= rules.DRAG_THRESHOLD_PX) drag.travelled = true;
    if (!drag.moved && Math.abs(dx) < rules.DRAG_THRESHOLD_PX) return;
    if (!drag.moved) startMoving(ctx);
    const days = dayDelta(dx, drag.view);
    if (days === drag.days && ctx.ghost) return;
    drag.days = days;
    drag.dates = rules.draggedDates(drag.row, drag.op, days);
    if (ctx.frame) return;
    ctx.frame = requestAnimationFrame(() => {
        ctx.frame = 0;
        showGhost(ctx);
    });
}

/** End the drag without a change: the ghost goes, the chart redraws what it held back. */
function cancel(ctx) {
    const drag = ctx.drag;
    ctx.drag = null;
    if (ctx.frame) cancelAnimationFrame(ctx.frame);
    ctx.frame = 0;
    if (drag && ctx.canvas.hasPointerCapture(drag.pointerId)) ctx.canvas.releasePointerCapture(drag.pointerId);
    removeGhost(ctx);
    ctx.canvas.classList.remove('sp-tl-dragging');
    if (drag && drag.moved) ctx.controller.setBusy(false);
}

function onPointerUp(ctx, event) {
    const drag = ctx.drag;
    if (!drag || event.pointerId !== drag.pointerId) return;
    event.stopPropagation();
    if (!drag.moved) {
        // A click: open the issue on the click that follows (see onClick). A press that wandered off is none.
        if (!drag.travelled) ctx.clickRef = drag.row.ref;
        cancel(ctx);
        return;
    }
    const change = rules.changeOf(drag.row, drag.dates);
    if (!change) {
        cancel(ctx);
        return;
    }
    drop(ctx, drag, change);
}

/** Preview and apply the change; the ghost stays until the dialog answers. */
async function drop(ctx, drag, change) {
    ctx.drag = null;
    ctx.held = drag;
    ctx.pending = true;
    if (ctx.frame) cancelAnimationFrame(ctx.frame);
    ctx.frame = 0;
    if (ctx.canvas.hasPointerCapture(drag.pointerId)) ctx.canvas.releasePointerCapture(drag.pointerId);
    showGhost(ctx);
    // The bar's keyboard stand-in, so the focus comes back to that issue after the dialog.
    const source = (ctx.overlay && ctx.overlay.querySelector(`[data-tl-proxy="${CSS.escape(drag.row.ref)}"]`)) || ctx.controller.el;
    try {
        await reschedule(ctx.controller, source, change);
        // The stand-in may have been rebuilt or re-sorted by the redraw: focus this issue's one again.
        const again = ctx.overlay && ctx.overlay.querySelector(`[data-tl-proxy="${CSS.escape(drag.row.ref)}"]`);
        if (again && document.activeElement !== again && source !== ctx.controller.el) again.focus({ preventScroll: true });
        keepFocus();
    } finally {
        ctx.pending = false;
        ctx.held = null;
        removeGhost(ctx);
        ctx.canvas.classList.remove('sp-tl-dragging');
        ctx.controller.setBusy(false);
    }
}

/** The click after a press we kept from ECharts: open the issue ourselves, and nothing else. */
function onClick(ctx, event) {
    if (!ctx.clickRef) return;
    const ref = ctx.clickRef;
    ctx.clickRef = '';
    event.stopPropagation();
    ctx.controller.open(ref, event);
}

/** Over a bar that drags, its ends show a resize cursor (after zrender set its own). */
function onHover(ctx, event) {
    if (ctx.drag || ctx.pending || !ctx.controller.state.dragOn || event.pointerType === 'touch') return;
    const hit = hitOf(ctx, event.target);
    const chart = ctx.controller.state.chart;
    if (!hit || !chart) return;
    const box = hit.el.getBoundingClientRect();
    const op = rules.operationAt(hit.entry.mark.kind, event.clientX, box.left, box.right);
    chart.getZr().setCursorStyle(op === rules.MOVE ? 'grab' : 'ew-resize');
}

/** Escape during a drag cancels it (and does nothing else). */
function onKeyDown(event) {
    if (event.key === 'Escape' && active && active.drag) {
        event.stopPropagation();
        cancel(active);
    }
}

// ---------------------------------------------------------------------------
// Wiring
// ---------------------------------------------------------------------------

/** The element option of a mark that drags: a grab cursor (ECharts' hover shows it). */
function decorate(option, entry, state) {
    if (!state.dragOn || !rules.canDrag(entry.row)) return option;
    return { ...option, cursor: 'grab' };
}

/** Follow one mounted chart: its pointer events, Escape, and whether dragging is on. */
function attach(controller) {
    if (contexts.has(controller.el) || !controller.el.hasAttribute('data-reschedule')) return;
    const canvas = controller.el.querySelector('[data-tl-canvas]');
    if (!canvas) return;
    const overlay = controller.el.querySelector('[data-tl-overlay]');
    const ctx = { controller, canvas, overlay, drag: null, held: null, pending: false, frame: 0, clickRef: '' };
    contexts.set(controller.el, ctx);
    controller.state.dragOn = dragOn();
    // Capture: before ECharts' own listeners on the element inside the canvas.
    canvas.addEventListener('pointerdown', (e) => onPointerDown(ctx, e), true);
    canvas.addEventListener('pointermove', (e) => onPointerMove(ctx, e), true);
    canvas.addEventListener('pointerup', (e) => onPointerUp(ctx, e), true);
    canvas.addEventListener('pointercancel', () => cancel(ctx), true);
    canvas.addEventListener('lostpointercapture', () => { if (ctx.drag) cancel(ctx); });
    canvas.addEventListener('click', (e) => onClick(ctx, e), true);
    canvas.addEventListener('pointermove', (e) => onHover(ctx, e));
}

/** Turn dragging on or off on every chart when the screen crosses DRAG_MEDIA; redraw for the cursors. */
function watchMedia() {
    if (!window.matchMedia) return;
    const query = window.matchMedia(DRAG_MEDIA);
    const update = () => {
        document.querySelectorAll('[data-sp-timeline]').forEach((el) => {
            const ctx = contexts.get(el);
            if (!ctx || ctx.controller.state.dragOn === query.matches) return;
            if (ctx.drag) cancel(ctx);
            ctx.controller.state.dragOn = query.matches;
            ctx.controller.redraw();
        });
    };
    if (query.addEventListener) query.addEventListener('change', update);
}

/** Drag to reschedule on every timeline of the page (*api*: window.spTimeline). */
export function initTimelineDrag(api) {
    if (!api || typeof api.onTimeline !== 'function') return;
    api.dragRules = rules;
    api.addDecorator(decorate);
    api.onTimeline((controller, event) => {
        if (event === 'mount') attach(controller);
    });
    document.addEventListener('keydown', onKeyDown, true);
    watchMedia();
}
