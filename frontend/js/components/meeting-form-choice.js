/* meetingFormChoice: one single-value field of the meeting form (Version, Sprint).

   The field holds a hidden input with the chosen id (the form value), the chosen value shown
   as a chip with a clear button, and a search field below it (filterCombobox in pickEvent
   mode) whose pick replaces the value. The server renders the starting value into all three,
   so the form posts it as it is without JavaScript. Data attributes on the root:

     data-value, data-label, data-note  the value the server rendered
     data-label-cleared                 what the live region says when the value is cleared
     data-label-chosen                  its prefix when a value is picked ("Version:")
     data-label-current, data-label-none  the field's description: "Chosen: <name>, <note>" or "Nothing chosen" */

export function meetingFormChoice() {
    return {
        value: '',
        label: '',
        note: '',
        announcement: '',

        init() {
            this.value = this.$root.dataset.value || '';
            this.label = this.$root.dataset.label || '';
            this.note = this.$root.dataset.note || '';
        },

        hasValue() {
            return this.value !== '';
        },

        isEmpty() {
            return this.value === '';
        },

        description() {
            if (this.value === '') return this.$root.dataset.labelNone || '';
            const chosen = `${this.$root.dataset.labelCurrent || ''} ${this.label}`.trim();
            return this.note ? `${chosen}, ${this.note}` : chosen;
        },

        noteHidden() {
            return this.note === '';
        },

        _say(text) {
            this.announcement = '';
            this.$nextTick(() => { this.announcement = text; });
        },

        choose(detail) {
            if (!detail || detail.value === undefined || detail.value === '') return;
            this.value = String(detail.value);
            this.label = String(detail.label || '');
            this.note = String(detail.secondary || '');
            const said = `${this.$root.dataset.labelChosen || ''} ${this.label}`.trim();
            this._say(this.note ? `${said}, ${this.note}` : said);
        },

        clear() {
            this.value = '';
            this.label = '';
            this.note = '';
            this._say(this.$root.dataset.labelCleared || '');
            // The clear button goes with the chip: move the focus to the field once its description
            // says nothing is chosen, without opening the suggestions (Enter would pick the first).
            this.$nextTick(() => {
                const combo = this.$root.querySelector('[data-pick-combo]');
                if (combo) combo.dispatchEvent(new CustomEvent('sp-combo-quiet-focus'));
            });
        }
    };
}
