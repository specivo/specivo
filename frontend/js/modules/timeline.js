/* The project timeline (Gantt) chart: an ECharts custom series, SVG renderer.

   The chart is a <div data-sp-timeline> rendered by pages/timeline/_body.html:
   a status line, the drawing area (role="img", the table under the chart is
   the accessible and narrow-screen representation) and a legend. Its data is
   the timeline endpoint (data-endpoint, the same grouping and filters as the
   table), read with spFetch.

   - Lanes, top to bottom: a heading per group, then its rows
     (timeline-layout.js). Bars run from start to the end of the due day and
     fill by done_ratio; a due-only issue is a diamond, a start-only one an
     open bar to today, a parent a bracket; overdue, at-risk and closed rows
     take their own colour (the table says the same in words).
   - A "precedes" relation is a line from the predecessor's end to the
     successor's start with an arrowhead; a violated one is dashed and red.
   - Today and version dates are mark lines, sprints mark areas.
   - The zoom presets (day, week, month) set the visible span; the slider and
     Ctrl + wheel change it. The preset is kept in the URL (replaceState) and in
     the grouping links and the filter form, so it survives their navigation.
   - The toolbar's Earlier, Today and Later buttons move the window by one
     span (timeline-pan.js); that position is the chart's own, not in the URL.
   - Clicking a mark opens its issue.

   Titles, version, sprint and group names are stored text: they reach the
   page only as text (DOM tooltips built with textContent, ECharts plain-text
   labels without rich styles), never as HTML. Colours come from the --sp-*
   tokens, read at draw time; the chart redraws when the theme changes.

   The chart option (model, theme, tooltips, renderItem) is timeline-chart.js;
   this module mounts it, keeps the zoom and follows htmx: swaps, cleanup and
   history restores (the body wrapper has hx-history="false", so no snapshot of
   private titles is kept). A redraw (resize, theme) keeps the span the user
   panned or zoomed to; a new read shows the preset.

   Extensions (rescheduling: timeline-drag.js, timeline-keys.js): every mount
   gets a controller (controllerOf) that onTimeline() callbacks receive
   ("mount", "draw"; a throwing callback is logged, the chart stays);
   decorators added with addDecorator() may extend each mark's element option;
   view() gives the visible span from the axis itself, so it holds after any
   pan or zoom; setBusy(true) holds resize and theme redraws until the drag
   ends; reload({keepView: true}) reads the rows again without resetting the
   span; open(ref) opens an issue as a click on its mark would. Extensions use
   window.spTimeline (or live in this bundle): a second bundle importing this
   module gets its own, empty registry. */

import { init, markMarks } from '../lib/echarts-gantt';
import { safeNextPath } from '../lib/safe-url';
import { fill, zoomOf, zoomRange } from './timeline-layout';
import * as layout from './timeline-layout';
import {
    SERIES_MARKS,
    addDecorator,
    buildModel,
    buildOption,
    canvasHeight,
    messages,
    readTheme,
    tickLabel,
} from './timeline-chart';

export { addDecorator, buildModel, buildOption, tickLabel };

const SELECTOR = '[data-sp-timeline]';
const BODY_SELECTOR = '#sp-timeline';
const THEME_ATTRS = ['class', 'style', 'data-theme', 'data-bs-theme'];

/** The mounted charts: element -> state. */
const mounted = new Map();
const listeners = [];
let watching = false;

function draw(state) {
    const canvas = state.canvas;
    if (!state.model || !state.model.axis || !state.model.lanes.length) return;
    state.theme = readTheme(state.el);
    state.themeKey = JSON.stringify(state.theme);
    state.width = canvas.clientWidth;
    if (!state.width) return;
    canvas.style.height = `${canvasHeight(state, state.width)}px`;
    try {
        // A redraw (resize, theme) keeps the span the user panned or zoomed to.
        const keep = state.chart && !state.resetView ? zoomWindow(state) : null;
        state.resetView = false;
        if (!state.chart) {
            markMarks();
            canvas.replaceChildren();
            state.chart = init(canvas, null, { renderer: 'svg' });
            state.chart.on('click', (params) => onChartClick(state, params));
        }
        state.chart.resize();
        // New data: drop the old elements first. The SVG renderer reuses an element for whatever
        // mark comes at its place, and the ecmeta_sp_* tags (markMarks) are written only when an
        // element is created, so a reused one would keep another issue's tags.
        if (state.freshData) state.chart.clear();
        state.freshData = false;
        state.chart.setOption(buildOption(state, state.width, keep), { notMerge: true });
        state.el.setAttribute('data-tl-drawn', String(++state.draws));
    } catch (error) {
        console.error('timeline: draw failed', error);
        setStatus(state, state.text.msg('error'), true);
        return;
    }
    notify(state, 'draw');
}

/** Tell the onTimeline() listeners; one failing extension does not break the chart or the others. */
function notify(state, event) {
    listeners.forEach((fn) => {
        try {
            fn(controllerOf(state), event);
        } catch (error) {
            console.error('timeline: listener failed', error);
        }
    });
}

/**
 * The dataZoom window (startValue, endValue), which a pan or zoom keeps up to date. The axis may
 * round its extent outward from it (nice ticks), so a redraw keeps this window, not the extent:
 * feeding the rounded extent back would widen the view at each redraw.
 */
function zoomWindow(state) {
    const zoom = (state.chart.getOption().dataZoom || [])[0];
    if (!zoom || !Number.isFinite(zoom.startValue) || !Number.isFinite(zoom.endValue)) return null;
    return { start: zoom.startValue, end: zoom.endValue };
}

/**
 * The visible span in milliseconds, read from the axis at the grid's edges (any pan or zoom
 * included, and the axis rounding): what maps pixels to time, for dragging.
 */
function viewRange(state) {
    if (!state.chart) return null;
    const grid = (state.chart.getOption().grid || [])[0];
    if (!grid) return null;
    // The chart's own width: during a resize the element is already wider or narrower than the
    // layout the axis still has.
    const left = Number(grid.left);
    const right = state.chart.getWidth() - Number(grid.right);
    if (!(right > left)) return null;
    const start = state.chart.convertFromPixel({ xAxisIndex: 0 }, left);
    const end = state.chart.convertFromPixel({ xAxisIndex: 0 }, right);
    if (!Number.isFinite(start) || !Number.isFinite(end)) return null;
    return { start, end, left, width: right - left };
}

function onChartClick(state, params) {
    if (params.seriesIndex !== SERIES_MARKS || params.componentType !== 'series') return;
    const entry = state.model.marks[Array.isArray(params.value) ? params.value[3] : -1];
    openRow(entry && entry.row, params.event && params.event.event);
}

/** Open a row's issue; Ctrl or Cmd + click (*pointer*) opens it in a new tab, as a link would. */
function openRow(row, pointer) {
    const path = row && safeNextPath(row.url);
    if (!path) return;
    if (pointer && (pointer.ctrlKey || pointer.metaKey)) window.open(spUrl(path), '_blank', 'noopener');
    else window.location.assign(spUrl(path));
}

// ---------------------------------------------------------------------------
// Zoom
// ---------------------------------------------------------------------------

/** *href* with the zoom parameter set (left out for the default). */
export function withZoom(href, zoom) {
    const url = new URL(href, window.location.origin);
    if (zoom === layout.DEFAULT_ZOOM) url.searchParams.delete('zoom');
    else url.searchParams.set('zoom', zoom);
    return `${url.pathname}${url.search}${url.hash}`;
}

/** Keep *zoom* in the URL, the zoom links, the grouping links and the filter form. */
function rememberZoom(body, zoom) {
    window.history.replaceState(window.history.state, '', withZoom(window.location.href, zoom));
    body.querySelectorAll('[data-tl-zoom]').forEach((link) => {
        const current = link.getAttribute('data-tl-zoom') === zoom;
        link.classList.toggle('sp-tl-seg-current', current);
        if (current) link.setAttribute('aria-current', 'true');
        else link.removeAttribute('aria-current');
    });
    // For a new tab (Ctrl + click). htmx read a boosted link's href when it processed it, so
    // keepZoomInRequest() puts the zoom into the request itself.
    body.querySelectorAll('[data-sp-tl-link]').forEach((link) => {
        link.setAttribute('href', withZoom(link.getAttribute('href'), zoom));
    });
    body.querySelectorAll('[data-tl-zoom-input]').forEach((input) => { input.value = zoom; });
}

/** Show a zoom preset's span on the chart of *state*. */
export function setZoom(state, zoom) {
    state.zoom = zoomOf(zoom);
    state.el.setAttribute('data-zoom', state.zoom);
    if (!state.chart || !state.model || !state.model.axis) return;
    const range = zoomRange(state.zoom, state.model.axis, state.model.todayMs);
    state.resetView = false;
    state.chart.dispatchAction({ type: 'dataZoom', dataZoomIndex: 0, startValue: range.start, endValue: range.end });
    // The tick labels follow the preset (days or months).
    state.chart.setOption({ xAxis: { axisLabel: { formatter: (value) => tickLabel(value, state.zoom) } } });
}

function onZoomClick(event) {
    const link = event.target instanceof Element ? event.target.closest('[data-tl-zoom]') : null;
    const body = link && link.closest(BODY_SELECTOR);
    if (!body || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const zoom = zoomOf(link.getAttribute('data-tl-zoom'));
    rememberZoom(body, zoom);
    body.querySelectorAll(SELECTOR).forEach((el) => {
        const state = mounted.get(el);
        if (state) setZoom(state, zoom);
    });
}

// ---------------------------------------------------------------------------
// Status, loading and mounting
// ---------------------------------------------------------------------------

async function fetchTimeline(url) {
    const response = await spFetch(url, { headers: { Accept: 'application/json' }, credentials: 'same-origin' });
    if (!response.ok) {
        const error = new Error(`HTTP ${response.status}`);
        error.status = response.status;
        throw error;
    }
    return response.json();
}

function setStatus(state, value, isError) {
    state.status.textContent = value;
    state.status.classList.toggle('sp-tl-status-error', Boolean(isError));
    state.el.classList.toggle('sp-tl-chart-failed', Boolean(isError));
}

/**
 * Read the timeline and draw it. A newer read wins over an older one still on its way. A first read
 * shows the zoom preset; with *keepView* (a read after the user rescheduled) the span shown stays.
 */
async function load(state, keepView = false) {
    const ticket = ++state.ticket;
    setStatus(state, state.text.msg('loading'), false);
    state.el.setAttribute('aria-busy', 'true');
    try {
        const data = await fetchTimeline(state.endpoint);
        if (ticket !== state.ticket) return;
        state.data = data;
        state.model = buildModel(data, state.grouping, state.text.groups);
        state.resetView = !(keepView && state.chart);
        state.freshData = true;
        setStatus(state, fill(state.text.msg('summary'), { rows: state.model.marks.length, links: state.model.deps.length }), false);
        draw(state);
    } catch (_e) {
        if (ticket !== state.ticket) return;
        setStatus(state, state.text.msg('error'), true);
    } finally {
        if (ticket === state.ticket) state.el.removeAttribute('aria-busy');
    }
}

/** What onTimeline() callbacks get: the state and the calls an extension needs. */
function controllerOf(state) {
    return {
        el: state.el,
        state,
        /** Read and draw again; {keepView: true} keeps the span the user panned or zoomed to. */
        reload: (options) => load(state, Boolean(options && options.keepView)),
        redraw: () => draw(state),
        /** Open the issue of row *ref* (a new tab when *pointer* had Ctrl or Cmd held), as a click on its mark. */
        open: (ref, pointer) => openRow(state.model && state.model.byRef.get(ref), pointer),
        /** The visible window in pixels and milliseconds: {start, end, left, width} (timeline-layout.js). */
        view: () => viewRange(state),
        /** While true (a drag in progress), resizes and theme changes wait; a redraw follows when it ends. */
        setBusy(busy) {
            state.busy = Boolean(busy);
            if (!state.busy && state.stale) {
                state.stale = false;
                draw(state);
            }
        },
    };
}

/** Call *fn(controller, event)* for every timeline mounted now and later ("mount") and after each draw ("draw"). */
export function onTimeline(fn) {
    if (typeof fn !== 'function') return;
    listeners.push(fn);
    mounted.forEach((state) => {
        try {
            fn(controllerOf(state), 'mount');
        } catch (error) {
            console.error('timeline: listener failed', error);
        }
    });
}

function watchSize(state) {
    let frame = 0;
    const onResize = () => {
        if (frame) return;
        frame = requestAnimationFrame(() => {
            frame = 0;
            if (!mounted.has(state.el)) return;
            const width = state.canvas.clientWidth;
            if (!width || width === state.width) return;
            redraw(state);
        });
    };
    // Every browser the app supports has ResizeObserver.
    if (typeof ResizeObserver !== 'function') return;
    state.observer = new ResizeObserver(onResize);
    state.observer.observe(state.canvas);
}

/** Draw again now, or after the drag (setBusy) that holds the chart ends. */
function redraw(state) {
    if (state.busy) state.stale = true;
    else draw(state);
}

function redrawOnThemeChange() {
    mounted.forEach((state) => {
        if (state.chart && JSON.stringify(readTheme(state.el)) !== state.themeKey) redraw(state);
    });
}

function unmount(el) {
    const state = mounted.get(el);
    if (!state) return;
    if (state.observer) state.observer.disconnect();
    if (state.chart) state.chart.dispose();
    state.chart = null;
    state.ticket += 1;
    mounted.delete(el);
}

/** Drop the charts whose element left the page (an htmx swap or a history restore replaced it). */
function unmountGone() {
    mounted.forEach((_state, el) => {
        if (!document.body.contains(el)) unmount(el);
    });
}

/**
 * Before htmx saves the page for Back: no live chart and no chart SVG in the snapshot. htmx skips
 * this event while the body wrapper carries hx-history="false" (as it does now, so no snapshot of
 * private titles is kept); this matters only if that attribute goes.
 */
function beforeHistorySave() {
    mounted.forEach((state, el) => {
        unmount(el);
        state.canvas.replaceChildren();
        el.removeAttribute('data-sp-timeline-mounted');
        el.removeAttribute('data-tl-drawn');
    });
}

/** Draw the timeline of one element. Safe to call twice. */
export function mountTimeline(el) {
    if (mounted.has(el)) return;
    const canvas = el.querySelector('[data-tl-canvas]');
    const status = el.querySelector('[data-tl-status]');
    const endpoint = safeNextPath(el.getAttribute('data-endpoint') || '');
    if (!canvas || !status || !endpoint) return;
    const state = {
        el,
        canvas,
        status,
        endpoint,
        grouping: el.getAttribute('data-grouping') || 'version',
        zoom: zoomOf(el.getAttribute('data-zoom')),
        description: canvas.getAttribute('aria-label') || '',
        text: messages(el),
        ticket: 0,
        draws: 0,
        data: null,
        model: null,
        theme: null,
        chart: null,
        themeKey: '',
        width: 0,
        observer: null,
        resetView: true,
        busy: false,
        freshData: false,
        stale: false,
    };
    // A page htmx restored from history may hold a drawing without a chart behind it.
    canvas.replaceChildren();
    el.removeAttribute('data-tl-drawn');
    mounted.set(el, state);
    watchSize(state);
    notify(state, 'mount');
    el.setAttribute('data-sp-timeline-mounted', '');
    load(state);
}

/** A boosted grouping or Clear link asks for the zoom shown now (htmx read its href earlier). */
function keepZoomInRequest(event) {
    const detail = event.detail || {};
    const elt = detail.elt;
    if (!(elt instanceof Element) || !elt.hasAttribute('data-sp-tl-link') || typeof detail.path !== 'string') return;
    const input = elt.closest(BODY_SELECTOR) && elt.closest(BODY_SELECTOR).querySelector('[data-tl-zoom-input]');
    if (input) detail.path = withZoom(detail.path, zoomOf(input.value));
}

/** Mount what htmx brought in (a swap or a history restore) and drop what it took away. */
function onHtmxLoad(event) {
    unmountGone();
    const elt = event.detail && event.detail.elt;
    if (!(elt instanceof Element)) return;
    if (elt.matches(SELECTOR)) mountTimeline(elt);
    elt.querySelectorAll(SELECTOR).forEach(mountTimeline);
}

function onCleanup(event) {
    const elt = event.target;
    if (!(elt instanceof Element)) return;
    mounted.forEach((_state, el) => {
        if (elt === el || elt.contains(el)) unmount(el);
    });
}

/** The filter field (its name) that had the focus when the last timeline request left, if any. */
let focusedField = '';

const FIELD_SELECTOR = '[data-filter-combo], [data-filter-chip]';

function fieldName(el) {
    const field = el instanceof Element ? el.closest(FIELD_SELECTOR) : null;
    return field ? field.getAttribute('data-filter-combo') || field.getAttribute('data-filter-chip') || '' : '';
}

function rememberFocus(event) {
    const elt = event.detail && event.detail.elt;
    if (!(elt instanceof Element) || !elt.closest(BODY_SELECTOR)) return;
    focusedField = fieldName(document.activeElement) || fieldName(elt);
}

/**
 * The element to focus after a swap took away the one that had the focus: the same control when
 * it is still there (by id); the filter field that had the focus (its chip's clear link, or its
 * text field once cleared); else Apply for the filters and the current grouping link otherwise.
 */
function focusAfterSwap(body, trigger) {
    const apply = body.querySelector('[data-testid="tl-apply"]');
    const name = focusedField;
    focusedField = '';
    if (trigger instanceof Element && trigger.id && document.getElementById(trigger.id)) return document.getElementById(trigger.id);
    if (name) {
        const quoted = CSS.escape(name);
        const field = body.querySelector(`[data-filter-chip="${quoted}"] a, [data-filter-combo="${quoted}"] input[type="text"]`);
        if (field) return field;
    }
    if (!(trigger instanceof Element) || trigger.closest('form') || trigger.id === 'sp-tl-clear') return apply;
    return body.querySelector('[data-testid="tl-groups"] [aria-current]') || apply;
}

/** After an htmx swap of the page body: tell a screen reader what it holds, and keep the focus near where it was. */
function afterSwap(event) {
    const body = document.querySelector(BODY_SELECTOR);
    if (!body || !(event.target instanceof Element) || !(event.target === body || body.contains(event.target))) return;
    unmountGone();
    body.querySelectorAll(SELECTOR).forEach(mountTimeline);
    const summary = body.querySelector('[data-sp-tl-announce]');
    const live = document.getElementById('sp-tl-status');
    if (summary && live) {
        // Empty first, so the same words are announced again.
        live.textContent = '';
        requestAnimationFrame(() => { live.textContent = summary.textContent.trim(); });
    }
    if (!document.activeElement || document.activeElement === document.body) {
        const config = event.detail && event.detail.requestConfig;
        const target = focusAfterSwap(body, config && config.elt);
        if (target) target.focus();
    }
}

function hideTipOnEscape(event) {
    if (event.key !== 'Escape') return;
    mounted.forEach((state) => {
        if (state.chart) state.chart.dispatchAction({ type: 'hideTip' });
    });
}

function watchPage() {
    if (watching) return;
    watching = true;
    document.addEventListener('click', onZoomClick);
    document.addEventListener('keydown', hideTipOnEscape);
    document.body.addEventListener('htmx:configRequest', keepZoomInRequest);
    document.body.addEventListener('htmx:beforeRequest', rememberFocus);
    document.body.addEventListener('htmx:afterSettle', afterSwap);
    document.addEventListener('htmx:load', onHtmxLoad);
    document.addEventListener('htmx:historyRestore', () => {
        unmountGone();
        document.querySelectorAll(SELECTOR).forEach(mountTimeline);
    });
    document.addEventListener('htmx:beforeCleanupElement', onCleanup);
    document.addEventListener('htmx:beforeHistorySave', beforeHistorySave);
    const observer = new MutationObserver(redrawOnThemeChange);
    observer.observe(document.documentElement, { attributes: true, attributeFilter: THEME_ATTRS });
    observer.observe(document.body, { attributes: true, attributeFilter: THEME_ATTRS });
    if (window.matchMedia) {
        const query = window.matchMedia('(prefers-color-scheme: dark)');
        if (query.addEventListener) query.addEventListener('change', redrawOnThemeChange);
    }
}

/** Draw every timeline on the page, and the ones an htmx swap brings. */
export function initTimelines() {
    // The pure layout functions too, for tests and for rescheduling (timeline-drag.js adds dragRules).
    // controllers(): the charts mounted now, read without registering a listener (timeline-pan.js, tests).
    window.spTimeline = {
        mount: mountTimeline,
        onTimeline,
        controllers: () => Array.from(mounted.values(), controllerOf),
        addDecorator,
        layout,
        buildModel,
        tickLabel,
    };
    watchPage();
    document.querySelectorAll(SELECTOR).forEach(mountTimeline);
}
