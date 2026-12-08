/* The behaviour of the recurrence controls (components/_recurrence_controls.html), shared by the
   recurring task form (recurringPatternForm) and the meeting series form (meetingSeriesForm).

   A component mixes these in with Object.assign(component, recurrenceControls()); it holds the rule
   in `form` (`byday` an array of MO..SU), translated weekday names in `labels.weekdays`, and its own
   `refreshFormPreview()`, called after each change. */
export function recurrenceControls() {
    return {
        /** Full weekday name for the weekday button's aria-label. */
        weekdayName(code) {
            const names = (this.labels && this.labels.weekdays) || {};
            return names[code] || code;
        },

        toggleByday(day) {
            const idx = this.form.byday.indexOf(day);
            if (idx === -1) {
                this.form.byday.push(day);
            } else {
                this.form.byday.splice(idx, 1);
            }
            this.refreshFormPreview();
        }
    };
}
