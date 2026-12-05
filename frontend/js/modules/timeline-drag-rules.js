/* Rescheduling on the timeline: the pure rules, no DOM and no ECharts.

   What a drag does to a row's dates, which dates the request carries, and
   where the ghost bar is drawn. timeline-drag.js (pointer) and
   timeline-keys.js (keyboard and the date form) use them; the E2E tests run
   them in the page through window.spTimeline.dragRules, as the layout
   functions (the repository has no JavaScript unit test runner).

   Days are whole UTC days, as in timeline-layout.js. */

import { BAR, DAY_MS, DERIVED, dayMs, isoDay, markOf } from './timeline-layout';

/** What a drag changes: both dates (move), the start only, the due date only. */
export const MOVE = 'move';
export const START = 'start';
export const DUE = 'due';

/** Pixels from a bar's end within which a press resizes instead of moving (a third of a short bar). */
export const EDGE_PX = 6;
/** Pixels the pointer must travel before a press becomes a drag (below it, a click). */
export const DRAG_THRESHOLD_PX = 4;

/** Why a row cannot be rescheduled: '' when it can. */
export function lockedReason(row) {
    if (!row) return 'rights';
    if (row.derived) return 'parent';
    if (row.closed) return 'closed';
    if (!row.editable) return 'rights';
    return '';
}

/** A row the reader may drag: editable, open and no parent. */
export function canDrag(row) {
    return lockedReason(row) === '';
}

/**
 * The operation of a press at *x* on a mark of *kind* spanning *left*..*right* (pixels): the ends of a
 * bar resize it, anywhere else moves. A milestone, an open bar and a bar too short to have ends move.
 */
export function operationAt(kind, x, left, right) {
    if (kind === DERIVED) return null;
    if (kind !== BAR) return MOVE;
    const width = right - left;
    const edge = Math.min(EDGE_PX, width / 3);
    if (edge < 2) return MOVE;
    if (x - left <= edge) return START;
    if (right - x <= edge) return DUE;
    return MOVE;
}

function shifted(iso, days) {
    const ms = dayMs(iso);
    return Number.isNaN(ms) ? '' : isoDay(ms + days * DAY_MS);
}

/**
 * A row's dates after a drag of *days* whole days: {start, due} as ISO dates ('' for none).
 * A move shifts every date the row has; a start resize never passes the due date and a due resize
 * never goes before the start, so the start is never after the due date.
 */
export function draggedDates(row, operation, days) {
    const start = row.start || '';
    const due = row.due || '';
    const n = Math.trunc(Number(days) || 0);
    if (operation === START && start) {
        const moved = shifted(start, n);
        return { start: due && moved > due ? due : moved, due };
    }
    if (operation === DUE && due) {
        const moved = shifted(due, n);
        return { start, due: start && moved < start ? start : moved };
    }
    return { start: start ? shifted(start, n) : '', due: due ? shifted(due, n) : '' };
}

/**
 * The change the preview gets for *row* now holding *dates*: only the dates that differ, and the
 * row's lock_version, so an issue changed since the chart was read is refused instead of planned.
 * Null when no date differs.
 */
export function changeOf(row, dates) {
    const change = { issue: row.ref };
    if (dates.start && dates.start !== (row.start || '')) change.start_date = dates.start;
    if (dates.due && dates.due !== (row.due || '')) change.due_date = dates.due;
    if (!change.start_date && !change.due_date) return null;
    if (Number.isInteger(row.lock_version)) change.lock_version = row.lock_version;
    return change;
}

/** The time span of the ghost for a row holding *dates*: where the chart would draw its mark (markOf). */
export function ghostSpan(dates, todayMs) {
    return markOf({ start: dates.start, due: dates.due }, todayMs);
}

/**
 * The date form's values checked: {change} to preview, or {error} naming the message to show
 * ('invalid', 'order', 'required', 'unchanged'). *original* is {start, due} as the form was read.
 */
export function formChange(row, original, values) {
    const start = (values.start || '').trim();
    const due = (values.due || '').trim();
    if ((start && Number.isNaN(dayMs(start))) || (due && Number.isNaN(dayMs(due)))) return { error: 'invalid' };
    // The preview keeps a date it is not sent, so a date cannot be cleared here.
    if ((original.start && !start) || (original.due && !due)) return { error: 'required' };
    if (start && due && start > due) return { error: 'order' };
    const change = changeOf({ ...row, start: original.start, due: original.due }, { start, due });
    return change ? { change } : { error: 'unchanged' };
}
