import {keepPageNotice, reloadWithNotice} from '../lib/page-notice';
import {dateChange, requestReschedule, savedNotice} from '../lib/reschedule';

/* The sidebar's date edit: each date input that differs from the page's value
   ({start_date, due_date}, a cleared date as null); null when nothing changed. */
export function editedDates(startInput, dueInput) {
    var out = {};
    var any = false;
    [['start_date', startInput], ['due_date', dueInput]].forEach(function (pair) {
        var input = pair[1];
        if (input && input.value !== input.defaultValue) {
            out[pair[0]] = input.value || null;
            any = true;
        }
    });
    return any ? out : null;
}

/* True when *edit* clears a date (that moves no one, so it saves directly). */
function clearsDate(edit) {
    return Object.keys(edit).some(function (k) { return edit[k] === null; });
}

export function issueSidebar(initial) {
        return {
            updating: false,
            showDocsHint: false,

            init() {
                if (!initial.docsHint) return;
                try {
                    const key = 'sp-issue-docs-hint:' + this.displayKey;
                    this.showDocsHint = sessionStorage.getItem(key) === String(this.lockVersion);
                    sessionStorage.removeItem(key);
                } catch (_e) {
                    // Browser storage can be disabled.
                }
            },

            rememberDocsHint(issue) {
                if (!issue.hints?.some(hint => hint.code === 'no_docs_link')) return;
                try {
                    sessionStorage.setItem('sp-issue-docs-hint:' + this.displayKey, String(issue.lock_version));
                } catch (_e) {
                    // Saving the issue does not depend on the hint.
                }
            },
            _datesPending: false,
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

            /* A start or due date change, committed with Enter or by leaving the field
               (not on every "change": a date input fires one for each complete date
               while the year is typed). Both dates go in one request, so one preview
               shows the whole move. Nothing else moving saves as before; otherwise the
               dialog applies the cascade, or the person changes only this issue, or
               cancels (the fields go back). Clearing a date moves no one, so it saves
               directly. Moving from one date to the other waits for the second. */
            commitDates(event) {
                if (event.type === 'keydown') event.preventDefault();
                var next = event.relatedTarget;
                if (event.type === 'blur' && next && next.hasAttribute && next.hasAttribute('data-sp-date-field')) return;
                this._rescheduleDates(event.target);
            },

            async _rescheduleDates(source) {
                var start = this.$refs.startDate;
                var due = this.$refs.dueDate;
                var edit = editedDates(start, due);
                if (!edit || this._datesPending) return;
                /* What the reloaded page confirms (lib/page-notice.js); without a plan, plain "Dates saved." */
                var fallback = this.$refs.dateLive ? this.$refs.dateLive.getAttribute('data-saved') : '';
                if (clearsDate(edit)) {
                    await this.updateFields(edit, fallback);
                    return;
                }
                this._datesPending = true;
                var change = dateChange(this.displayKey, edit.start_date, edit.due_date);
                var result = await requestReschedule(source, {changes: [change], allowOnly: true, skipWhenSimple: true});
                this._datesPending = false;
                if (result.action === 'applied') {
                    reloadWithNotice(savedNotice(result));
                } else if (result.action === 'only' || result.action === 'simple') {
                    await this.updateFields(edit, savedNotice(result, fallback));
                } else {
                    start.value = start.defaultValue;
                    due.value = due.defaultValue;
                    this._say(this.$refs.dateLive, 'reverted');
                }
            },

            /* Read out the text in *region*'s data-<key> attribute. */
            _say(region, key) {
                if (!region) return;
                region.textContent = '';
                setTimeout(function () { region.textContent = region.getAttribute('data-' + key) || ''; }, 50);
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
                var values = {};
                values[fieldName] = value;
                await this.updateFields(values);
            },

            /* Save *values* ({field: value}) in one PATCH; the page reloads once saved,
               and confirms the save with *notice* when one is given. */
            async updateFields(values, notice) {
                this.updating = true;
                var payload = Object.assign({lock_version: this.lockVersion}, values);
                try {
                    var res = await spFetch('/api/v1/issues/' + this.displayKey + '/', {
                        method: 'PATCH',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify(payload)
                    });
                    if (res.ok) {
                        if (initial.docsHint && Object.hasOwn(values, 'status_id')) {
                            this.rememberDocsHint(await res.json());
                        }
                        keepPageNotice(notice);
                        window.location.reload();
                    }
                } catch (_e) {
                    /* request failed */
                }
                this.updating = false;
            }
        };
    }
