/* Panning the timeline without dragging: the toolbar's Earlier, Today and Later buttons
   (pages/timeline/_toolbar.html, [data-tl-pan]).

   Each button moves the chart's window (its dataZoom) by one visible span, or centres it on today,
   with the span kept (timeline-layout.js panRange). The buttons need the chart, so the group stays
   hidden until a chart is drawn. The position is the chart's own: it is not kept in the URL, and a
   new read (grouping, filters, a zoom preset) shows the preset's window around today again.

   At an end of the axis the button that would go further carries aria-disabled (it keeps the
   focus, so a keyboard user pressing it again stays where they are); a press then says that the
   window is already at that end. After every move, and after a zoom preset changed the window in
   place (no page load to announce it), the days shown are read out in the page's live region.

   An extension of the chart through window.spTimeline (onTimeline for the draws, controllers()
   for the charts mounted now), like the drag and keyboard modules. */

import { formatDay } from './timeline-chart';
import { DAY_MS, fill, panEdges, panRange } from './timeline-layout';
import { announce } from './timeline-reschedule';

const GROUP_SELECTOR = '[data-tl-pan]';
const BUTTON_SELECTOR = '[data-tl-pan-to]';
const ZOOM_SELECTOR = '[data-tl-zoom]';
const BODY_SELECTOR = '#sp-timeline';

/** The ECharts instances that already report their dataZoom changes to us. */
const watched = new WeakSet();

/** The dataZoom window {start, end} of *state*'s chart, or null before it is drawn. */
function windowOf(state) {
    const chart = state && state.chart;
    if (!chart || !state.model || !state.model.axis) return null;
    const zoom = (chart.getOption().dataZoom || [])[0];
    if (!zoom || !Number.isFinite(zoom.startValue) || !Number.isFinite(zoom.endValue)) return null;
    return { start: zoom.startValue, end: zoom.endValue };
}

function groupOf(controller) {
    const body = controller.el.closest(BODY_SELECTOR);
    return body ? body.querySelector(GROUP_SELECTOR) : null;
}

/** Show the buttons and mark the ones that would not move the window (at an end of the axis). */
export function syncPan(controller) {
    const group = groupOf(controller);
    const view = windowOf(controller.state);
    if (!group || !view) return;
    group.hidden = false;
    const edges = panEdges(view, controller.state.model.axis);
    group.querySelectorAll(BUTTON_SELECTOR).forEach((button) => {
        const move = button.getAttribute('data-tl-pan-to');
        const stuck = (move === 'earlier' && edges.atStart) || (move === 'later' && edges.atEnd);
        if (stuck) button.setAttribute('aria-disabled', 'true');
        else button.removeAttribute('aria-disabled');
    });
}

/** The days a window shows, in words ("Shown: Dec 1, 2026 to Feb 22, 2027"). */
function windowText(controller, view) {
    const message = controller.el.getAttribute('data-msg-window') || '';
    // The window ends at the end of its last day: name that day, not the next one.
    const last = Math.max(view.start, view.end - DAY_MS);
    return fill(message, { start: formatDay(view.start), end: formatDay(last) });
}

/** Read out *prefix* (if any) and the days *controller*'s chart shows now. */
function sayWindow(controller, prefix) {
    const view = windowOf(controller.state);
    if (!view) return;
    announce([prefix, windowText(controller, view)].filter(Boolean).join(' '));
}

/** Move the window of *controller*'s chart: *move* is earlier, today or later. */
export function pan(controller, move) {
    const state = controller.state;
    const view = windowOf(state);
    if (!view) return;
    const range = panRange(move, view, state.model.axis, state.model.todayMs);
    if (range && (range.start !== view.start || range.end !== view.end)) {
        state.chart.dispatchAction({ type: 'dataZoom', dataZoomIndex: 0, startValue: range.start, endValue: range.end });
    }
    syncPan(controller);
    sayWindow(controller, '');
}

/** The controllers of the charts inside the page body *body*. */
function controllersIn(api, body) {
    return api.controllers().filter((controller) => body.contains(controller.el));
}

function onPanClick(api, event) {
    const button = event.target instanceof Element ? event.target.closest(BUTTON_SELECTOR) : null;
    const body = button && button.closest(BODY_SELECTOR);
    if (!body) return;
    event.preventDefault();
    const move = button.getAttribute('data-tl-pan-to');
    const stuck = button.getAttribute('aria-disabled') === 'true';
    controllersIn(api, body).forEach((controller) => {
        if (stuck) sayWindow(controller, controller.el.getAttribute(`data-msg-pan-${move === 'earlier' ? 'start' : 'end'}`));
        else pan(controller, move);
    });
}

/**
 * A zoom preset changed the window in place (timeline.js handled the click and kept the page):
 * say which preset and the days it shows, as a page load would have made itself heard.
 */
function onZoomClick(api, event) {
    const link = event.target instanceof Element ? event.target.closest(ZOOM_SELECTOR) : null;
    const body = link && link.closest(BODY_SELECTOR);
    if (!body || !event.defaultPrevented) return;
    const name = link.textContent.trim();
    controllersIn(api, body).forEach((controller) => sayWindow(controller, name ? `${name}.` : ''));
}

/** Keep the buttons in step with a window the slider, a drag or Shift + wheel moved (once a frame). */
function watchChart(controller) {
    const chart = controller.state.chart;
    if (!chart || watched.has(chart)) return;
    watched.add(chart);
    let frame = 0;
    chart.on('datazoom', () => {
        if (frame) return;
        frame = requestAnimationFrame(() => {
            frame = 0;
            syncPan(controller);
        });
    });
}

/** Wire the pan buttons to every timeline *api* (window.spTimeline) mounts. */
export function initTimelinePan(api) {
    if (!api || typeof api.onTimeline !== 'function' || typeof api.controllers !== 'function') return;
    document.addEventListener('click', (event) => onPanClick(api, event));
    // After timeline.js's own listener (added earlier), which decides whether the zoom stays in place.
    document.addEventListener('click', (event) => onZoomClick(api, event));
    api.onTimeline((controller, event) => {
        if (event !== 'draw') return;
        watchChart(controller);
        syncPan(controller);
    });
}
