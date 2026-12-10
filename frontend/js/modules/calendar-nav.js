/* Calendar pages: keep the reader's place when the calendar body swaps, and say what changed.

   The pager, the view switch, the filter form and "Show two more weeks" are boosted inside
   #sp-calendar: htmx fetches the new period or filter, swaps the body in and pushes the URL.
   The pressed control is replaced with it, so the focus moves on purpose:
   - after "Show two more weeks", to the heading of the first day it added (the first day on or
     after its date that has items), else to the period heading;
   - after a day is picked in the month grid (its number or "+N more" on a phone), to that day's
     cell, so the grid keeps the keyboard; after Previous day or Next day of the week on a phone,
     to the day's heading ([data-sp-cal-select]);
   - otherwise, and after Back or Forward, to the period heading.
   The body's summary ([data-sp-cal-summary]: days with items, overdue, notes) is then written
   into the live region #sp-cal-status, so a screen reader hears the result as well as the
   period; a failed request writes the region's data-error text there instead.
   Without JavaScript the links and the form are plain page loads and nothing here runs. */

const TARGET_ID = 'sp-calendar';
const STATUS_ID = 'sp-cal-status';

function announce(text) {
    const region = document.getElementById(STATUS_ID);
    if (!region || !text) return;
    // Cleared first, so the same text twice in a row is read again.
    region.textContent = '';
    window.setTimeout(() => { region.textContent = text; }, 50);
}

function firstDayFrom(root, iso) {
    const days = root.querySelectorAll('[data-testid="cal-day"][data-day]');
    for (const day of days) {
        if (day.getAttribute('data-day') >= iso) return day.querySelector('h3');
    }
    return null;
}

function pickedDay(root, select) {
    if (!select) return null;
    if (select === 'list') return root.querySelector('#sp-cal-dayl-h');
    return root.querySelector(`[role="gridcell"][data-date="${select}"]`);
}

function settle(moreFrom, select) {
    const root = document.getElementById(TARGET_ID);
    if (!root) return;
    const target = (moreFrom && firstDayFrom(root, moreFrom)) || pickedDay(root, select)
        || root.querySelector('[data-sp-calendar-focus]');
    if (target) target.focus();
    const summary = root.querySelector('[data-sp-cal-summary]');
    announce(summary ? summary.textContent.trim() : '');
}

export function initCalendarNav() {
    let pending = null;
    document.addEventListener('htmx:beforeRequest', (event) => {
        const elt = event.detail && event.detail.elt;
        pending = elt && elt.closest && elt.closest(`#${TARGET_ID}`)
            ? {
                more: elt.getAttribute('data-sp-calendar-more') || '',
                select: elt.getAttribute('data-sp-cal-select') || '',
            }
            : null;
    });
    document.addEventListener('htmx:afterRequest', (event) => {
        if (!pending || (event.detail && event.detail.successful)) return;
        pending = null;
        const region = document.getElementById(STATUS_ID);
        if (region) announce(region.getAttribute('data-error') || '');
    });
    document.addEventListener('htmx:afterSettle', (event) => {
        const target = event.detail && event.detail.target;
        if (!pending || !target || target.id !== TARGET_ID) return;
        const { more, select } = pending;
        pending = null;
        settle(more, select);
    });
    document.addEventListener('htmx:historyRestore', () => {
        if (document.getElementById(TARGET_ID)) settle('', '');
    });
}
