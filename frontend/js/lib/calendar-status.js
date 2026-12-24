/* The calendar pages' live region (#sp-cal-status in pages/calendar/index.html): what a screen reader hears
   after the calendar changes without the focus moving (a swap, the day popover's list arriving). */

const STATUS_ID = 'sp-cal-status';

export function announce(text) {
    const region = document.getElementById(STATUS_ID);
    if (!region || !text) return;
    // Cleared first, so the same text twice in a row is read again.
    region.textContent = '';
    window.setTimeout(() => { region.textContent = text; }, 50);
}

/* The region's own text for a failed request (its data-error). */
export function errorText() {
    const region = document.getElementById(STATUS_ID);
    return region ? region.getAttribute('data-error') || '' : '';
}
