import {dateChange, requestReschedule} from '../lib/reschedule';

/* A date input fires "change" for every complete date while the year is typed
   (0002, 0020, 0202, 2026): wait this long for the typing to stop before
   asking for a preview. */
var DATE_SETTLE_MS = 600;

export function issueSidebar(initial) {
        return {
            updating: false,
            _dateTimer: null,
            displayKey: initial.displayKey || '',
            lockVersion: initial.lockVersion || 0,

            /* CSP-safe event handlers for select/input changes */
            onSelectInt(fieldName, event) {
                this.updateField(fieldName, parseInt(event.target.value) || null);
            },
            onSelectIntRequired(fieldName, event) {
                this.updateField(fieldName, parseInt(event.target.value));
            },
            onInputChange(fieldName, event) {
                this.updateField(fieldName, event.target.value || null);
            },

            /* A start or due date change: the reschedule preview decides first
               whether other issues would move. Nothing else moving saves as
               before; otherwise the dialog applies the cascade, or the person
               changes only this issue, or cancels (the field goes back).
               Clearing a date moves no one, so it saves directly. */
            onDateChange(fieldName, event) {
                var input = event.target;
                clearTimeout(this._dateTimer);
                this._dateTimer = setTimeout(() => { this._rescheduleDate(fieldName, input); }, DATE_SETTLE_MS);
            },

            async _rescheduleDate(fieldName, input) {
                var value = input.value || null;
                if (!value) {
                    await this.updateField(fieldName, null);
                    return;
                }
                var change = fieldName === 'start_date'
                    ? dateChange(this.displayKey, value, null)
                    : dateChange(this.displayKey, null, value);
                var result = await requestReschedule(input, {changes: [change], allowOnly: true, skipWhenSimple: true});
                if (result.action === 'applied') {
                    window.location.reload();
                } else if (result.action === 'only' || result.action === 'simple') {
                    await this.updateField(fieldName, value);
                } else {
                    input.value = input.defaultValue;
                }
            },

            /* Save an hours field from its "<ref>H" and "<ref>M" inputs; the button
               names both in data-field and data-ref. Blank inputs send null,
               which clears the estimate; a zero estimated hours is sent as
               null too (it reads as no estimate). */
            saveHours(event) {
                var field = event.currentTarget.dataset.field;
                var ref = event.currentTarget.dataset.ref;
                var hInput = this.$refs[ref + 'H'].value;
                var mInput = this.$refs[ref + 'M'].value;
                var h = parseInt(hInput) || 0;
                var m = Math.min(parseInt(mInput) || 0, 59);
                var typed = hInput !== '' || mInput !== '';
                var total = (field === 'estimated_hours' ? (h || m) : typed) ? Math.round((h + m / 60) * 100) / 100 : null;
                this.updateField(field, total);
            },

            async updateField(fieldName, value) {
                this.updating = true;
                var payload = {lock_version: this.lockVersion};
                payload[fieldName] = value;
                try {
                    var res = await spFetch('/api/v1/issues/' + this.displayKey + '/', {
                        method: 'PATCH',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify(payload)
                    });
                    if (res.ok) {
                        window.location.reload();
                    }
                } catch (_e) {
                    /* request failed */
                }
                this.updating = false;
            }
        };
    }
