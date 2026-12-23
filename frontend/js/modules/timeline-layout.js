/* The project timeline's geometry and layout: pure functions over plain values.

   No DOM and no ECharts here, so the rules are easy to test and to reuse: the
   chart (modules/timeline.js) draws with them, and dragging a bar to
   reschedule (timeline-drag.js) turns pixels back into days with
   the same mapping.

   Days are whole UTC days: an ISO date "2026-12-05" is the millisecond of its
   UTC midnight (dayMs), and the chart's time axis runs in UTC (useUTC), so a
   reader's time zone or a daylight-saving change never moves a bar. The
   server already gave the dates in the reader's zone. A bar covers its due
   day: it ends at the start of the next day. */

/** One day in milliseconds. */
export const DAY_MS = 86400000;

/** The visible span of each zoom preset, in days. */
export const ZOOM_DAYS = Object.freeze({ day: 14, week: 84, month: 365 });
export const DEFAULT_ZOOM = 'week';
/** How much of the visible span lies before today when a zoom preset is chosen. */
const BEFORE_TODAY = 0.2;

/** Mark kinds: a bar (start and due), a milestone (due only), an open bar (start only), a parent's bar. */
export const BAR = 'bar';
export const MILESTONE = 'milestone';
export const OPEN = 'open';
export const DERIVED = 'derived';

/** Lane kinds: a group heading or an issue row. */
export const LANE_GROUP = 'group';
export const LANE_ROW = 'row';

const ISO_DAY = /^(\d{4})-(\d{2})-(\d{2})$/;

/** The UTC midnight of an ISO date (YYYY-MM-DD) in milliseconds; NaN for anything else. */
export function dayMs(iso) {
    const match = typeof iso === 'string' ? ISO_DAY.exec(iso) : null;
    if (!match) return NaN;
    const year = Number(match[1]);
    const month = Number(match[2]) - 1;
    const day = Number(match[3]);
    const date = new Date(Date.UTC(2000, month, day));
    date.setUTCFullYear(year);
    // 2026-02-31 would roll over into March: not a date.
    if (date.getUTCMonth() !== month || date.getUTCDate() !== day) return NaN;
    return date.getTime();
}

/** The ISO date (YYYY-MM-DD) of a UTC millisecond. */
export function isoDay(ms) {
    return new Date(ms).toISOString().slice(0, 10);
}

/** The zoom preset *value* names, or the default one. */
export function zoomOf(value) {
    return Object.prototype.hasOwnProperty.call(ZOOM_DAYS, value) ? value : DEFAULT_ZOOM;
}

/** The time axis of a window {first_day, last_day}: from the first day's start to the last day's end. */
export function axisRange(window) {
    const min = dayMs(window && window.first_day);
    const last = dayMs(window && window.last_day);
    if (Number.isNaN(min) || Number.isNaN(last) || last < min) return null;
    return { min, max: last + DAY_MS };
}

/**
 * The part of the axis a zoom preset shows: its span of days, starting a
 * little before today, kept inside the axis; the whole axis when it is
 * shorter than the span.
 */
export function zoomRange(zoom, axis, todayMs) {
    const span = ZOOM_DAYS[zoomOf(zoom)] * DAY_MS;
    if (axis.max - axis.min <= span) return { start: axis.min, end: axis.max };
    const today = Number.isFinite(todayMs) ? todayMs : axis.min;
    let start = today - Math.round((span * BEFORE_TODAY) / DAY_MS) * DAY_MS;
    start = Math.min(Math.max(start, axis.min), axis.max - span);
    return { start, end: start + span };
}

/** The pan buttons' moves: one span back, centred on today, one span on. */
export const PAN_MOVES = Object.freeze(['earlier', 'today', 'later']);

/**
 * The window a pan button shows: the visible span *view* ({start, end}) moved
 * by one span earlier or later, or centred on today's day (a whole day
 * boundary), kept inside the axis with its length unchanged; null for an
 * unknown move or an empty window.
 */
export function panRange(move, view, axis, todayMs) {
    if (!view || !axis || !PAN_MOVES.includes(move)) return null;
    const length = Math.min(view.end - view.start, axis.max - axis.min);
    if (!(length > 0)) return null;
    let start = view.start;
    if (move === 'earlier') start -= length;
    else if (move === 'later') start += length;
    else {
        const today = Number.isFinite(todayMs) ? todayMs : view.start;
        start = Math.round((today + DAY_MS / 2 - length / 2) / DAY_MS) * DAY_MS;
    }
    start = Math.min(Math.max(start, axis.min), axis.max - length);
    return { start, end: start + length };
}

/** Whether the window *view* already touches the axis' start and end (a pan that way changes nothing). */
export function panEdges(view, axis) {
    if (!view || !axis) return { atStart: true, atEnd: true };
    // Within a minute: the slider rounds its values a little.
    const slack = 60000;
    return { atStart: view.start <= axis.min + slack, atEnd: view.end >= axis.max - slack };
}

/** The tone of a row's mark: closed, overdue, at risk (any other marker) or normal. */
export function markTone(row) {
    if (row.closed) return 'closed';
    const markers = Array.isArray(row.markers) ? row.markers : [];
    if (markers.some((m) => m && m.code === 'overdue')) return 'overdue';
    if (markers.some((m) => m && m.code)) return 'risk';
    return 'normal';
}

/**
 * The mark of a row: its kind and the time it covers. A bar runs from its
 * start to the end of its due day; a milestone covers its due day; an open
 * bar (start only) runs to the end of today, or one day when it starts later;
 * a parent's bar (derived) is drawn as a bracket over its children's span.
 * Null when the row has no usable date.
 */
export function markOf(row, todayMs) {
    const start = dayMs(row.start);
    const due = dayMs(row.due);
    const hasStart = !Number.isNaN(start);
    const hasDue = !Number.isNaN(due);
    if (hasStart && hasDue) {
        const from = Math.min(start, due);
        return { kind: row.derived ? DERIVED : BAR, start: from, end: Math.max(start, due) + DAY_MS };
    }
    if (hasDue) return { kind: MILESTONE, start: due, end: due + DAY_MS };
    if (hasStart) {
        const until = Number.isFinite(todayMs) ? Math.max(todayMs, start) : start;
        return { kind: row.derived ? DERIVED : OPEN, start, end: until + DAY_MS, open: true };
    }
    return null;
}

/** Fill a message's %(name)s placeholders (and turn %% into %). */
export function fill(message, values) {
    // One pass, so a value holding %% or %(x)s is left as it is.
    return String(message || '').replace(/%%|%\((\w+)\)s/g, (match, name) => {
        if (match === '%%') return '%';
        return name in values ? String(values[name]) : match;
    });
}

/**
 * The heading of a group: a version's or person's name, a parent's key and
 * title, or the page's words for "none" and "other" (*labels*). Empty for the
 * single group of grouping "none" ("all"), which has no heading.
 */
export function groupLabel(group, grouping, labels) {
    if (!group || group.key === 'all') return '';
    if (group.key === 'none') return labels.none || '';
    if (group.key === 'other') return labels.other || '';
    if (grouping === 'parent') return [group.key, group.label].filter(Boolean).join(' ');
    return group.label || group.key;
}

/**
 * The lanes of the chart, top to bottom: a heading lane per group (none for
 * the single group "all"), then its rows in the endpoint's order (parents
 * before children). Each row lane knows its depth in the parent tree.
 * @returns {{lanes: Array<Object>, laneOf: Map<string, number>}}
 */
export function layoutLanes(data, grouping, labels) {
    const lanes = [];
    const laneOf = new Map();
    const rows = Array.isArray(data.rows) ? data.rows : [];
    const byGroup = new Map();
    rows.forEach((row) => {
        if (!byGroup.has(row.group)) byGroup.set(row.group, []);
        byGroup.get(row.group).push(row);
    });
    const groups = (Array.isArray(data.groups) ? data.groups : []).filter((g) => g && byGroup.has(g.key));
    // A row whose group is not listed still gets a lane, at the end.
    byGroup.forEach((_rows, key) => {
        if (!groups.some((g) => g.key === key)) groups.push({ key, label: null });
    });
    groups.forEach((group) => {
        const label = groupLabel(group, grouping, labels || {});
        if (group.key !== 'all') lanes.push({ type: LANE_GROUP, key: group.key, label });
        // A row is indented under its parent only when the parent is in the same group.
        const depth = new Map();
        byGroup.get(group.key).forEach((row) => {
            const level = row.parent && depth.has(row.parent) ? depth.get(row.parent) + 1 : 0;
            depth.set(row.ref, level);
            laneOf.set(row.ref, lanes.length);
            lanes.push({ type: LANE_ROW, ref: row.ref, row, depth: level });
        });
    });
    return { lanes, laneOf };
}

/**
 * The points of a dependency line from the end of the predecessor (*from*,
 * pixels) to the start of the successor (*to*): out to the right by *gap*,
 * down or up to the successor's lane, and in. When the successor starts too
 * close or before (a violated link, often), the line turns back between the
 * lanes: right, to the middle between the lanes, left past the successor's
 * start, then into it.
 */
export function dependencyPoints(from, to, gap) {
    const step = Math.max(2, gap);
    if (to.x - from.x >= step * 2) {
        const elbow = from.x + step;
        return [[from.x, from.y], [elbow, from.y], [elbow, to.y], [to.x, to.y]];
    }
    const out = from.x + step;
    const back = to.x - step;
    const middle = from.y === to.y ? from.y - step : (from.y + to.y) / 2;
    return [[from.x, from.y], [out, from.y], [out, middle], [back, middle], [back, to.y], [to.x, to.y]];
}

/** The arrowhead at the end of a dependency line, pointing right into the successor. */
export function arrowHead(point, size) {
    const [x, y] = point;
    return [[x, y], [x - size, y - size * 0.6], [x - size, y + size * 0.6]];
}

/** Pixels per day of a view {start, end (ms), left, width (px)}. */
export function pixelsPerDay(view) {
    const span = view.end - view.start;
    return span > 0 ? (view.width * DAY_MS) / span : 0;
}

/** The x pixel of a time in a view. */
export function xOf(ms, view) {
    return view.left + ((ms - view.start) / (view.end - view.start)) * view.width;
}

/** The time at an x pixel of a view. */
export function msAt(x, view) {
    return view.start + ((x - view.left) / view.width) * (view.end - view.start);
}

/** Whole days a horizontal move of *dx* pixels covers in a view (rounded to the nearest day). */
export function dayDelta(dx, view) {
    const perDay = pixelsPerDay(view);
    if (!perDay) return 0;
    const days = Math.round(dx / perDay);
    return days === 0 ? 0 : days; // never -0
}
