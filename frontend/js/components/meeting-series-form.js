/* The meeting series form (pages/meetings/series_form.html).

   meetingSeriesForm holds the rule for the shared recurrence controls (recurrenceControls): the
   server renders the form's values as JSON in `data-rule` and the weekday names in
   `data-weekdays`; the fields carry names, so the form posts as a plain form.

   meetingSeriesTopics keeps the standing topics: each is a chip with two hidden inputs, `topic`
   (the issue key) and `topic_label`. The chips the server rendered stay plain DOM; the ones added
   here come from `added`. The issue picker (filterCombobox in pickEvent mode) dispatches
   `sp-series-topic-pick`; an issue already listed is not added twice. Each change is announced in
   the fieldset's live region. */
import { recurrenceControls } from './recurrence-controls';

function readJson(el, name, fallback) {
    try {
        return JSON.parse(el.getAttribute(name) || '') || fallback;
    } catch (_e) {
        return fallback;
    }
}

export function meetingSeriesForm() {
    return Object.assign({
        form: { freq: 'weekly', rrule_interval: 1, byday: [], bymonthday: '', bysetpos: '', ends: 'never', count: '', until: '' },
        labels: { weekdays: {} },

        init() {
            const rule = readJson(this.$root, 'data-rule', {});
            this.form = Object.assign({}, this.form, rule, { byday: (rule.byday || []).slice() });
            this.labels = { weekdays: readJson(this.$root, 'data-weekdays', {}) };
        },

        /* The series form has no live preview: the series page lists the occurrences once saved. */
        refreshFormPreview() {}
    }, recurrenceControls());
}

function keys(root) {
    return Array.from(root.querySelectorAll('input[name="topic"]')).map((input) => input.value.toUpperCase());
}

export function meetingSeriesTopics() {
    return {
        added: [],
        announcement: '',

        _say(text) {
            this.announcement = '';
            this.$nextTick(() => { this.announcement = text; });
        },

        add(detail) {
            if (!detail || !detail.value) return;
            const key = String(detail.value).toUpperCase();
            const label = `${key} ${detail.secondary || ''}`.trim();
            if (!keys(this.$root).includes(key)) this.added.push({ key, label });
            this._say(label);
        },

        removeAdded(topic) {
            this.added = this.added.filter((t) => t.key !== topic.key);
            this._say(this.removeLabel(topic.label));
        },

        removeServer(event) {
            const item = event.target.closest('li');
            if (!item) return;
            const label = item.querySelector('.sp-series-topic-label');
            const list = item.parentElement;
            item.remove();
            this._say(this.removeLabel(label ? label.textContent.trim() : ''));
            const next = list && list.querySelector('.sp-meeting-person-remove');
            const field = this.$root.querySelector('input[role="combobox"]');
            (next || field)?.focus();
        },

        removeLabel(label) {
            return `${this.$root.getAttribute('data-label-removed') || ''} ${label}`.trim();
        }
    };
}
