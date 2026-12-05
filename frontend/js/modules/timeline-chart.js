/* The project timeline's chart option: the model built from the endpoint's
   answer, the theme read from the --sp-* tokens, the DOM tooltips and the
   ECharts custom series (renderItem) of bands, marks and dependency lines.

   No state of its own beyond the decorators (addDecorator); mounting, zoom
   and the htmx wiring are in timeline.js. Titles, version, sprint and group
   names reach the page only as text: DOM tooltips built with textContent and
   ECharts plain-text labels (no `rich` styles anywhere, so "{a|b}" in a title
   stays literal; keep it that way). */

import { markName } from '../lib/echarts-gantt';
import { safeNextPath } from '../lib/safe-url';
import {
    BAR,
    DAY_MS,
    DERIVED,
    LANE_GROUP,
    MILESTONE,
    OPEN,
    arrowHead,
    axisRange,
    dayMs,
    dependencyPoints,
    fill,
    layoutLanes,
    markOf,
    markTone,
    zoomRange,
} from './timeline-layout';

const LANE_HEIGHT = 30;
const LANE_HEIGHT_NARROW = 26;
const NARROW = 640;
const GRID_TOP = 34;
// Room under the grid for the today and version labels, above the slider.
const GRID_BOTTOM = 60;
export const SERIES_MARKS = 1;
const SERIES_DEPS = 2;

// ---------------------------------------------------------------------------
// Data
// ---------------------------------------------------------------------------

export function text(value) {
    return typeof value === 'string' ? value : '';
}

/** The rows of a response, with the fields the chart reads, as plain values. */
export function cleanRows(rows) {
    return (Array.isArray(rows) ? rows : []).filter((r) => r && typeof r.ref === 'string').map((r) => ({
        ref: r.ref,
        url: text(r.url),
        title: text(r.title),
        start: text(r.start),
        due: text(r.due),
        shape: text(r.shape),
        group: text(r.group),
        parent: text(r.parent),
        status: text(r.status),
        closed: r.closed === true,
        done_ratio: Math.min(100, Math.max(0, Number(r.done_ratio) || 0)),
        markers: Array.isArray(r.markers) ? r.markers.filter((m) => m && typeof m.code === 'string') : [],
        editable: r.editable === true,
        derived: r.derived === true,
        // Absent stays absent: changeOf() then sends none, rather than 0 (always "changed meanwhile").
        lock_version: Number.isInteger(r.lock_version) ? r.lock_version : undefined,
    }));
}

/**
 * Everything the chart draws, from one endpoint response: the lanes, a mark
 * per row, the dependency lines between rows that have lanes, the version
 * and sprint markers, the axis and today.
 */
export function buildModel(data, grouping, labels) {
    const window = data && data.window ? data.window : {};
    const todayMs = dayMs(window.today);
    const rows = cleanRows(data && data.rows);
    const { lanes, laneOf } = layoutLanes({ rows, groups: data && data.groups }, grouping, labels);
    const byRef = new Map(rows.map((row) => [row.ref, row]));
    const marks = [];
    rows.forEach((row) => {
        const mark = markOf(row, todayMs);
        if (mark) marks.push({ row, mark, lane: laneOf.get(row.ref), tone: markTone(row) });
    });
    const markOfRef = new Map(marks.map((entry) => [entry.row.ref, entry]));
    const deps = [];
    (Array.isArray(data && data.dependencies) ? data.dependencies : []).forEach((dep) => {
        const from = dep && markOfRef.get(dep.from);
        const to = dep && markOfRef.get(dep.to);
        if (!from || !to) return;
        deps.push({ from, to, delay: Number(dep.delay) || 0, violated: dep.violated === true });
    });
    let axis = axisRange(window);
    if (!axis && marks.length) {
        axis = {
            min: Math.min(...marks.map((m) => m.mark.start)),
            max: Math.max(...marks.map((m) => m.mark.end)),
        };
    }
    const plan = Array.isArray(data && data.markers) ? data.markers : [];
    return {
        lanes,
        laneOf,
        byRef,
        marks,
        deps,
        axis,
        todayMs,
        versions: plan.filter((m) => m && m.kind === 'version' && !Number.isNaN(dayMs(m.date))),
        sprints: plan.filter((m) => m && m.kind === 'sprint' && !Number.isNaN(dayMs(m.start)) && !Number.isNaN(dayMs(m.end))),
        truncated: data && data.truncated === true,
    };
}

// ---------------------------------------------------------------------------
// Theme and messages
// ---------------------------------------------------------------------------

function cssVar(style, name, fallback) {
    const value = style.getPropertyValue(name).trim();
    return value || fallback;
}

/**
 * The colours of the theme in effect on *el*. Text uses --sp-text-primary and
 * --sp-text-secondary.
 */
export function readTheme(el) {
    const style = getComputedStyle(el);
    return {
        text: cssVar(style, '--sp-text-primary', '#1a1a2e'),
        secondary: cssVar(style, '--sp-text-secondary', '#4a4a5a'),
        surface: cssVar(style, '--sp-bg-elevated', '#ffffff'),
        band: cssVar(style, '--sp-bg-page', '#f7f6f2'),
        border: cssVar(style, '--sp-border', '#e5e3dc'),
        font: cssVar(style, '--sp-font-body', 'system-ui, sans-serif'),
        tones: {
            normal: cssVar(style, '--sp-chart-2', '#2563EB'),
            risk: cssVar(style, '--sp-warning-text', '#92400E'),
            overdue: cssVar(style, '--sp-danger', '#DC2626'),
            closed: cssVar(style, '--sp-status-closed', '#6B7280'),
        },
        derived: cssVar(style, '--sp-text-secondary', '#4a4a5a'),
        dependency: cssVar(style, '--sp-text-secondary', '#4a4a5a'),
        violated: cssVar(style, '--sp-danger', '#DC2626'),
        today: cssVar(style, '--sp-danger', '#DC2626'),
        version: cssVar(style, '--sp-chart-4', '#7C3AED'),
        sprint: cssVar(style, '--sp-accent', '#c49a3c'),
    };
}

export function messages(el) {
    const msg = (name) => el.getAttribute(`data-msg-${name}`) || '';
    let markers;
    try {
        markers = JSON.parse(el.getAttribute('data-marker-labels') || '{}');
    } catch (_e) {
        markers = {}; // Markers fall back to their codes.
    }
    return {
        msg,
        markers,
        groups: { none: el.getAttribute('data-group-none') || '', other: el.getAttribute('data-group-other') || '' },
    };
}

/** A date of the axis or a tooltip in the page's language (the days are UTC days). */
export function formatDay(ms, options) {
    return spFormatDate(new Date(ms), Object.assign({ timeZone: 'UTC' }, options || { year: 'numeric', month: 'short', day: 'numeric' }));
}

/** The label of a tick of the time axis at a zoom: day and month, or the month (with the year in January). */
export function tickLabel(ms, zoom) {
    if (zoom === 'month') {
        const date = new Date(ms);
        return formatDay(ms, date.getUTCMonth() === 0 ? { month: 'short', year: 'numeric' } : { month: 'short' });
    }
    return formatDay(ms, { day: 'numeric', month: 'short' });
}

/** The text of a calendar marker of a row (its code when the page gave no words for it). */
export function markerText(labels, marker) {
    const words = labels[marker.code];
    if (!words) return marker.code.replace(/_/g, ' ');
    const date = dayMs(marker.date);
    return fill(words, {
        name: text(marker.name),
        ref: text(marker.ref),
        date: Number.isNaN(date) ? '' : formatDay(date, { month: 'short', day: 'numeric' }),
    });
}

// ---------------------------------------------------------------------------
// Tooltips (DOM nodes, text only)
// ---------------------------------------------------------------------------

function line(className, value) {
    const el = document.createElement('div');
    el.className = className;
    el.textContent = value;
    return el;
}

/** A row's start and due date in words ("Start: Dec 8, 2026", "No due date: …"), with the page's messages. */
export function rowDates(msg, row) {
    const start = dayMs(row.start);
    const due = dayMs(row.due);
    return [
        Number.isNaN(start) ? msg('no-start') : fill(msg('start'), { date: formatDay(start) }),
        Number.isNaN(due) ? msg('no-due') : fill(msg('due'), { date: formatDay(due) }),
    ];
}

function dateLines(state, entry) {
    const lines = rowDates(state.text.msg, entry.row);
    if (entry.mark.kind === MILESTONE) lines.push(state.text.msg('milestone'));
    return lines;
}

/** The tooltip of a row's mark: key, title, dates, status, progress, markers and broken links. */
export function markTooltip(state, entry) {
    const { msg, markers } = state.text;
    const { row, mark } = entry;
    const box = document.createElement('div');
    box.className = 'sp-tl-tip';
    box.append(line('sp-tl-tip-ref', row.ref));
    if (row.title) box.append(line('sp-tl-tip-title', row.title));
    dateLines(state, entry).forEach((value) => box.append(line('sp-tl-tip-meta', value)));
    const status = [row.status, row.closed ? msg('closed') : ''].filter(Boolean);
    if (status.length) box.append(line('sp-tl-tip-meta', Array.from(new Set(status)).join(' · ')));
    if (mark.kind === BAR || mark.kind === OPEN) box.append(line('sp-tl-tip-meta', fill(msg('done'), { percent: row.done_ratio })));
    if (mark.kind === DERIVED) box.append(line('sp-tl-tip-meta', msg('derived')));
    const reschedule = rescheduleNote(state, row);
    if (reschedule) box.append(reschedule);
    const broken = state.model.deps.filter((d) => d.violated && d.to.row.ref === row.ref).map((d) => d.from.row.ref);
    broken.forEach((ref) => box.append(line('sp-tl-tip-risk', fill(msg('violated'), { ref }))));
    row.markers
        .filter((marker) => !(marker.code === 'starts_before_predecessor_ends' && broken.includes(marker.ref)))
        .forEach((marker) => box.append(line('sp-tl-tip-risk', markerText(markers, marker))));
    if (safeNextPath(row.url)) box.append(line('sp-tl-tip-hint', msg('open-hint')));
    return box;
}

/**
 * On a page that offers rescheduling: why a row does not drag (closed, or no right to edit; a
 * parent's own line says it already), or how it drags while dragging is on. Null otherwise.
 */
function rescheduleNote(state, row) {
    if (!state.el || !state.el.hasAttribute('data-reschedule') || row.derived) return null;
    const { msg } = state.text;
    if (row.closed) return line('sp-tl-tip-meta', msg('locked-closed'));
    if (!row.editable) return line('sp-tl-tip-meta', msg('locked-rights'));
    return state.dragOn ? line('sp-tl-tip-hint', msg('drag-hint')) : null;
}

/** The tooltip of a dependency line: who precedes whom, the delay, and whether it is broken. */
export function dependencyTooltip(state, dep) {
    const { msg } = state.text;
    const box = document.createElement('div');
    box.className = 'sp-tl-tip';
    box.append(line('sp-tl-tip-ref', fill(msg('precedes'), { from: dep.from.row.ref, to: dep.to.row.ref })));
    if (dep.delay) box.append(line('sp-tl-tip-meta', fill(msg('delay'), { days: dep.delay })));
    if (dep.violated) box.append(line('sp-tl-tip-risk', fill(msg('violated'), { ref: dep.from.row.ref })));
    return box;
}

function tooltip(state, params) {
    if (params.componentType === 'markLine' || params.componentType === 'markArea') {
        return line('sp-tl-tip-meta', text(params.name));
    }
    const index = Array.isArray(params.value) ? params.value[3] : -1;
    if (params.seriesIndex === SERIES_MARKS) {
        const entry = state.model.marks[index];
        return entry ? markTooltip(state, entry) : '';
    }
    if (params.seriesIndex === SERIES_DEPS) {
        const dep = state.model.deps[Array.isArray(params.value) ? params.value[4] : -1];
        return dep ? dependencyTooltip(state, dep) : '';
    }
    return '';
}

// ---------------------------------------------------------------------------
// Drawing
// ---------------------------------------------------------------------------

const decorators = [];

/**
 * Extend each mark's element option: fn(option, entry, state) returns the option to draw. The
 * option is always the mark's own (rect group, polygon…, named sp-tl:<kind>:<ref>), never the state
 * cue drawn after it, whatever the row's tone.
 */
export function addDecorator(fn) {
    if (typeof fn === 'function') decorators.push(fn);
}

function decorate(state, option, entry) {
    return decorators.reduce((current, fn) => fn(current, entry, state) || current, option);
}

function barElement(entry, box, colour) {
    const { row } = entry;
    const children = [{
        type: 'rect',
        name: markName(BAR, row.ref),
        shape: { x: box.x, y: box.y, width: box.width, height: box.height, r: 3 },
        style: { fill: colour, fillOpacity: 0.3, stroke: colour, lineWidth: 1 },
    }];
    if (row.done_ratio > 0) {
        children.push({
            type: 'rect',
            name: markName('progress', row.ref),
            shape: { x: box.x, y: box.y, width: (box.width * row.done_ratio) / 100, height: box.height, r: 3 },
            style: { fill: colour },
            silent: true,
        });
    }
    return { type: 'group', children, cursor: 'pointer' };
}

function milestoneElement(entry, box, colour, theme) {
    const size = Math.min(box.height, 16) / 2;
    const cx = box.x + box.width / 2;
    const cy = box.y + box.height / 2;
    return {
        type: 'polygon',
        name: markName(MILESTONE, entry.row.ref),
        shape: { points: [[cx, cy - size], [cx + size, cy], [cx, cy + size], [cx - size, cy]] },
        style: { fill: colour, stroke: theme.surface, lineWidth: 1 },
        cursor: 'pointer',
    };
}

function openElement(entry, box, colour) {
    const tip = box.x + box.width;
    const mid = box.y + box.height / 2;
    return {
        type: 'group',
        cursor: 'pointer',
        children: [
            {
                type: 'rect',
                name: markName(OPEN, entry.row.ref),
                shape: { x: box.x, y: box.y, width: box.width, height: box.height, r: [3, 0, 0, 3] },
                style: { fill: colour, fillOpacity: 0.15, stroke: colour, lineWidth: 1, lineDash: [4, 3] },
            },
            {
                type: 'polyline',
                name: markName('open-end', entry.row.ref),
                shape: { points: [[tip - 4, box.y + 2], [tip, mid], [tip - 4, box.y + box.height - 2]] },
                style: { stroke: colour, lineWidth: 1.5, fill: null },
                silent: true,
            },
        ],
    };
}

function derivedElement(entry, box, colour) {
    const height = Math.max(4, box.height * 0.35);
    const notch = Math.min(6, box.width / 2);
    const bottom = box.y + height;
    const right = box.x + box.width;
    return {
        type: 'group',
        cursor: 'pointer',
        children: [
            {
                type: 'rect',
                name: markName(DERIVED, entry.row.ref),
                shape: { x: box.x, y: box.y, width: box.width, height },
                style: { fill: colour },
            },
            {
                type: 'polygon',
                silent: true,
                shape: { points: [[box.x, bottom], [box.x + notch, bottom], [box.x, bottom + notch]] },
                style: { fill: colour },
            },
            {
                type: 'polygon',
                silent: true,
                shape: { points: [[right, bottom], [right - notch, bottom], [right, bottom + notch]] },
                style: { fill: colour },
            },
        ],
    };
}

const MARK_ELEMENTS = { [BAR]: barElement, [MILESTONE]: milestoneElement, [OPEN]: openElement, [DERIVED]: derivedElement };

function renderMark(state, params, api) {
    const entry = state.model.marks[api.value(3)];
    if (!entry) return null;
    const lane = api.value(0);
    const left = api.coord([api.value(1), lane]);
    const right = api.coord([api.value(2), lane]);
    const height = api.size([0, 1])[1] * 0.6;
    const box = { x: left[0], y: left[1] - height / 2, width: Math.max(2, right[0] - left[0]), height };
    const theme = state.theme;
    const colour = entry.mark.kind === DERIVED ? theme.derived : theme.tones[entry.tone];
    const option = MARK_ELEMENTS[entry.mark.kind](entry, box, colour, theme);
    const decorated = decorate(state, option, entry);
    const cue = toneCue(entry, box, colour);
    return cue ? { type: 'group', children: [decorated, cue] } : decorated;
}

/**
 * The shape after a mark that says its state without colour (the legend shows them): a hollow
 * triangle when at risk, a filled one when overdue, a check when closed; none when on track.
 */
export function toneCue(entry, box, colour) {
    if (entry.mark.kind === DERIVED || entry.tone === 'normal') return null;
    const size = Math.max(6, Math.min(9, box.height * 0.6));
    const x = box.x + box.width + 4;
    const mid = box.y + box.height / 2;
    const name = markName(`cue-${entry.tone}`, entry.row.ref);
    if (entry.tone === 'closed') {
        return {
            type: 'polyline',
            name,
            silent: true,
            shape: { points: [[x, mid], [x + size * 0.35, mid + size * 0.4], [x + size, mid - size * 0.45]] },
            style: { stroke: colour, lineWidth: 2, fill: null },
        };
    }
    return {
        type: 'polygon',
        name,
        silent: true,
        shape: { points: [[x + size / 2, mid - size / 2], [x + size, mid + size / 2], [x, mid + size / 2]] },
        style: entry.tone === 'overdue' ? { fill: colour, stroke: colour, lineWidth: 1.5 } : { fill: null, stroke: colour, lineWidth: 1.5 },
    };
}

function renderDependency(state, params, api) {
    const dep = state.model.deps[api.value(4)];
    if (!dep) return null;
    const from = api.coord([api.value(0), api.value(1)]);
    const to = api.coord([api.value(2), api.value(3)]);
    const gap = Math.max(6, api.size([0, 1])[1] * 0.3);
    const points = dependencyPoints({ x: from[0], y: from[1] }, { x: to[0], y: to[1] }, gap);
    const colour = dep.violated ? state.theme.violated : state.theme.dependency;
    const kind = dep.violated ? 'dep-violated' : 'dep';
    return {
        type: 'group',
        children: [
            {
                type: 'polyline',
                name: markName(kind, dep.to.row.ref),
                shape: { points },
                style: { stroke: colour, lineWidth: dep.violated ? 1.75 : 1.25, lineDash: dep.violated ? [5, 3] : null, fill: null },
            },
            {
                type: 'polygon',
                shape: { points: arrowHead(points[points.length - 1], 6) },
                style: { fill: colour },
            },
        ],
    };
}

function renderBand(state, params, api) {
    const lane = api.value(0);
    const centre = api.coord([api.value(1), lane])[1];
    const height = api.size([0, 1])[1];
    const coordSys = params.coordSys;
    return {
        type: 'rect',
        silent: true,
        shape: { x: coordSys.x, y: centre - height / 2, width: coordSys.width, height },
        style: { fill: state.theme.band },
    };
}

function laneLabels(state) {
    return state.model.lanes.map((lane, index) => {
        if (lane.type === LANE_GROUP) {
            return { value: String(index), textStyle: { fontWeight: 600, color: state.theme.text } };
        }
        return { value: String(index) };
    });
}

function laneText(state, narrow, index) {
    const lane = state.model.lanes[Number(index)];
    if (!lane) return '';
    if (lane.type === LANE_GROUP) return lane.label;
    const indent = '  '.repeat(Math.min(lane.depth, 4));
    return narrow ? `${indent}${lane.ref}` : `${indent}${lane.ref}  ${lane.row.title}`;
}

function planMarkers(state) {
    const { theme, model } = state;
    const lines = [];
    if (Number.isFinite(model.todayMs)) {
        lines.push({
            xAxis: model.todayMs + DAY_MS / 2,
            name: state.text.msg('today'),
            lineStyle: { color: theme.today, type: 'solid', width: 2 },
            label: { formatter: () => state.text.msg('today'), color: theme.text, position: 'end', distance: 4 },
        });
    }
    model.versions.forEach((version) => {
        lines.push({
            xAxis: dayMs(version.date) + DAY_MS,
            name: text(version.name),
            lineStyle: { color: theme.version, type: [6, 3], width: 1.5 },
            label: { formatter: () => text(version.name), color: theme.text, position: 'end', distance: 4, width: 120, overflow: 'truncate' },
        });
    });
    const areas = model.sprints.map((sprint) => [
        {
            xAxis: dayMs(sprint.start),
            name: text(sprint.name),
            itemStyle: { color: theme.sprint, opacity: 0.08 },
            label: { formatter: () => text(sprint.name), color: theme.secondary, position: 'insideTop', width: 140, overflow: 'truncate' },
        },
        { xAxis: dayMs(sprint.end) + DAY_MS },
    ]);
    return {
        markLine: { symbol: 'none', silent: false, animation: false, data: lines },
        markArea: { silent: false, animation: false, data: areas },
    };
}

/** The ECharts option for the model of *state* at width *width*. */
export function buildOption(state, width, keep = null) {
    const { model, theme } = state;
    const narrow = width <= NARROW;
    const range = keep || zoomRange(state.zoom, model.axis, model.todayMs);
    const labelWidth = narrow ? 84 : Math.min(260, Math.max(160, width * 0.24));
    const marksData = model.marks.map((entry, index) => [entry.lane, entry.mark.start, entry.mark.end, index]);
    const depsData = model.deps.map((dep, index) => [dep.from.mark.end, dep.from.lane, dep.to.mark.start, dep.to.lane, index]);
    const bandsData = model.lanes.map((lane, index) => (lane.type === LANE_GROUP ? [index, model.axis.min] : null)).filter(Boolean);
    return {
        animation: false,
        useUTC: true,
        textStyle: { color: theme.text, fontFamily: theme.font },
        aria: { enabled: true, label: { description: state.description } },
        grid: { left: labelWidth + 12, right: 20, top: GRID_TOP, bottom: GRID_BOTTOM },
        tooltip: {
            trigger: 'item',
            confine: true,
            // The pointer can move onto the tooltip without hiding it (WCAG 1.4.13); Escape hides it.
            enterable: true,
            backgroundColor: theme.surface,
            borderColor: theme.border,
            textStyle: { color: theme.text, fontFamily: theme.font },
            formatter: (params) => tooltip(state, params),
        },
        xAxis: {
            type: 'time',
            position: 'top',
            min: model.axis.min,
            max: model.axis.max,
            axisLine: { lineStyle: { color: theme.border } },
            axisLabel: { color: theme.secondary, hideOverlap: true, formatter: (value) => tickLabel(value, state.zoom) },
            splitLine: { show: true, lineStyle: { color: theme.border, opacity: 0.6 } },
        },
        yAxis: {
            type: 'category',
            inverse: true,
            data: laneLabels(state),
            axisTick: { show: false },
            axisLine: { lineStyle: { color: theme.border } },
            axisLabel: {
                color: theme.text,
                width: labelWidth,
                overflow: 'truncate',
                align: 'left',
                margin: labelWidth + 4,
                formatter: (value) => laneText(state, narrow, value),
            },
        },
        dataZoom: [
            {
                type: 'slider',
                xAxisIndex: 0,
                filterMode: 'none',
                startValue: range.start,
                endValue: range.end,
                minValueSpan: 7 * DAY_MS,
                bottom: 10,
                height: 22,
                labelFormatter: (value) => formatDay(value),
                textStyle: { color: theme.secondary },
                borderColor: theme.border,
            },
            {
                type: 'inside',
                xAxisIndex: 0,
                filterMode: 'none',
                minValueSpan: 7 * DAY_MS,
                // The page scrolls with the wheel; Ctrl + wheel zooms, Shift + wheel pans.
                zoomOnMouseWheel: 'ctrl',
                moveOnMouseWheel: 'shift',
                // On touch screens a swipe scrolls the box; the slider pans.
                moveOnMouseMove: !coarsePointer(),
            },
        ],
        series: [
            {
                type: 'custom',
                name: 'bands',
                silent: true,
                z: 0,
                renderItem: (params, api) => renderBand(state, params, api),
                encode: { y: 0, x: 1 },
                data: bandsData,
            },
            {
                type: 'custom',
                name: 'marks',
                clip: true,
                z: 3,
                renderItem: (params, api) => renderMark(state, params, api),
                encode: { y: 0, x: [1, 2], tooltip: [] },
                data: marksData,
                ...planMarkers(state),
            },
            {
                type: 'custom',
                name: 'dependencies',
                clip: true,
                z: 2,
                renderItem: (params, api) => renderDependency(state, params, api),
                encode: { x: [0, 2], y: [1, 3], tooltip: [] },
                data: depsData,
            },
        ],
    };
}

function coarsePointer() {
    return Boolean(window.matchMedia && window.matchMedia('(pointer: coarse)').matches);
}

/** The canvas height for the model of *state* at width *width*. */
export function canvasHeight(state, width) {
    return GRID_TOP + GRID_BOTTOM + state.model.lanes.length * laneHeight(width);
}

function laneHeight(width) {
    return width <= NARROW ? LANE_HEIGHT_NARROW : LANE_HEIGHT;
}

