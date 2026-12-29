/* Project settings → Client requests (pages/projects/_request_settings.html): which client messages wait for a
   reply, how long they may, and the project's working hours. All of it is saved with one PATCH
   /api/v1/projects/{key}/. What the form can tell is wrong is said at its field before anything is sent; the
   route checks everything again. */
import { apiErrorMessage } from '../lib/api-error';
import { fillIn, readTexts } from '../lib/chat-forms';

const MIDNIGHT = '24:00';
const MIN_DAY = 60;

function minutes(clock) {
    const [hours, rest] = clock.split(':').map(Number);
    return hours * 60 + rest;
}

/** The API's end of a working day: a time field cannot say 24:00, so 00:00 stands for it. */
export function endOfDay(end) {
    return end === '00:00' ? MIDNIGHT : end;
}

/** The field that is wrong and the key of its text, or null. */
export function problemOf(values, limits) {
    const outside = (value) => value === '' || Number.isNaN(Number(value)) || Number(value) < limits.min || Number(value) > limits.max;
    if (outside(values.gap)) return { field: 'gap', text: 'badGap' };
    if (values.requiresIssue && outside(values.issueGap)) return { field: 'issueGap', text: 'badGap' };
    if (!values.weekdays.length) return { field: 'weekdays', text: 'needDay' };
    if (!values.start || !values.end) return { field: values.start ? 'end' : 'start', text: 'needTime' };
    if (minutes(endOfDay(values.end)) - minutes(values.start) < MIN_DAY) return { field: 'end', text: 'endFirst' };
    return null;
}

const FIELDS = {
    gap: 'request-gap', issueGap: 'request-issue-gap', start: 'working-start', end: 'working-end',
    timezone: 'working-timezone', holiday: 'working-holiday',
};

export function projectRequestSettings() {
    return {
        projectKey: '',
        rule: '',
        gap: '',
        issueGap: '',
        requiresIssue: false,
        reactions: false,
        onCalendar: true,
        timezone: '',
        weekdays: [],
        start: '',
        end: '',
        holidays: [],
        holiday: '',
        bad: '',
        badText: '',
        saving: false,
        failed: false,
        message: '',
        texts: {},

        init() {
            const root = this.$el;
            const values = JSON.parse(root.dataset.values);
            const hours = values.working_hours;
            this.texts = readTexts(root);
            this.projectKey = root.dataset.projectKey;
            this.rule = values.conversation_request_rule;
            this.gap = String(values.request_gap_hours);
            this.issueGap = String(values.request_issue_gap_hours);
            this.requiresIssue = values.request_requires_issue;
            this.reactions = values.staff_reaction_answers;
            this.onCalendar = values.requests_on_calendar;
            this.timezone = hours.timezone || '';
            this.weekdays = hours.weekdays.map(String);
            this.start = hours.start;
            this.end = hours.end;
            this.holidays = hours.holidays;
            this._root = root;
            const gap = root.querySelector('#request-gap');
            this._limits = { min: Number(gap.min), max: Number(gap.max) };
        },

        get holidayRows() {
            return this.holidays.map((day) => {
                const label = this.dayLabel(day);
                return { day, label, removeLabel: fillIn(this.texts.remove, { day: label }) };
            });
        },

        dayLabel(day) {
            const at = new Date(`${day}T00:00:00Z`);
            const options = { timeZone: 'UTC', year: 'numeric', month: 'short', day: 'numeric', weekday: 'short' };
            try {
                return at.toLocaleDateString((this._root.dataset.language || 'en').replace('_', '-'), options);
            } catch (_e) {
                return day;
            }
        },

        async say(text, failed) {
            this.message = '';
            await this.$nextTick();
            this.failed = failed;
            this.message = text;
        },

        async refuse(field, text) {
            this.bad = field;
            this.badText = text;
            this.message = ''; // the status line is only for what became of saving
            await this.$nextTick();
            const el = field === 'weekdays'
                ? this._root.querySelector('.sp-request-days input')
                : document.getElementById(FIELDS[field]);
            if (el) el.focus();
        },

        async addHoliday() {
            if (!this.holiday) {
                await this.refuse('holiday', this.texts.needHoliday);
                return;
            }
            this.bad = '';
            const day = this.holiday;
            if (!this.holidays.includes(day)) this.holidays = [...this.holidays, day].sort();
            this.holiday = '';
            await this.say(fillIn(this.texts.added, { day: this.dayLabel(day) }), false);
        },

        async removeHoliday(row) {
            this.holidays = this.holidays.filter((day) => day !== row.day);
            document.getElementById(FIELDS.holiday).focus();
            await this.say(fillIn(this.texts.removed, { day: row.label }), false);
        },

        body() {
            return {
                conversation_request_rule: this.rule,
                request_gap_hours: Number(this.gap),
                request_requires_issue: this.requiresIssue,
                ...(this.requiresIssue ? { request_issue_gap_hours: Number(this.issueGap) } : {}),
                staff_reaction_answers: this.reactions,
                requests_on_calendar: this.onCalendar,
                working_hours: {
                    timezone: this.timezone.trim() || null,
                    weekdays: this.weekdays.map(Number).sort(),
                    start: this.start,
                    end: endOfDay(this.end),
                    holidays: this.holidays,
                },
            };
        },

        async save() {
            if (this.saving) return;
            const problem = problemOf(this, this._limits);
            if (problem) {
                await this.refuse(problem.field, this.texts[problem.text]);
                return;
            }
            this.bad = '';
            this.saving = true;
            try {
                const res = await spFetch(`/api/v1/projects/${encodeURIComponent(this.projectKey)}/`, {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(this.body()),
                });
                if (res.ok) await this.say(this.texts.saved, false);
                else await this.sayRefused(res);
            } catch (_e) {
                await this.say(this.texts.connect, true);
            }
            this.saving = false;
        },

        async sayRefused(res) {
            const body = await res.json().catch(() => ({}));
            const text = fillIn(this.texts.failed, { message: apiErrorMessage(body, this.texts.unknown) });
            if (JSON.stringify(body).includes('timezone')) await this.refuse('timezone', text);
            else await this.say(text, true);
        },
    };
}
