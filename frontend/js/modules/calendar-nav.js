/* Calendar pages: keep the reader's place when the calendar body swaps.

   The pager, the view switch, the filter form and "Show two more weeks" are boosted inside
   #sp-calendar: htmx fetches the new period or filter, swaps the body in and pushes the URL.
   The pressed control is replaced with it, so the focus moves on purpose: after "Show two more
   weeks" to the heading of the first day it added (or the period heading when that day is
   empty), otherwise to the period heading, which a screen reader then reads. Without JavaScript
   the links and the form are plain page loads and nothing here runs. */

const TARGET_ID = 'sp-calendar';

export function initCalendarNav() {
    let pending = null;
    document.addEventListener('htmx:beforeRequest', (event) => {
        const elt = event.detail && event.detail.elt;
        if (!elt || !elt.closest || !elt.closest(`#${TARGET_ID}`)) {
            pending = null;
            return;
        }
        pending = { day: elt.getAttribute('data-sp-calendar-more') || '' };
    });
    document.addEventListener('htmx:afterSettle', () => {
        if (!pending) return;
        const { day } = pending;
        pending = null;
        const root = document.getElementById(TARGET_ID);
        if (!root) return;
        const target = (day && document.getElementById(day)) || root.querySelector('[data-sp-calendar-focus]');
        if (target) target.focus();
    });
}
