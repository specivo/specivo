/* Bulk date change on the issue list (pages/issues/list.html, form [data-sp-bulk-dates]).

   The rows' checkboxes belong to the form (form="sp-bulk-dates", name
   "issue", the issue key as value and its id in data-issue-id). Submitting
   sends every selected issue, with the dates typed (a blank date is kept),
   through the reschedule preview dialog: when nothing else moves it applies
   at once, otherwise the person sees the plan. "Change only the selected
   issues" writes the dates with the bulk update API and leaves the
   followers alone. The page reloads after a change. */
import {readI18n} from '../components/header-timer';
import {dateChange, requestReschedule} from '../lib/reschedule';

/** The form for *count* from CLDR plural forms ({one: '%(num)s issue', other: ...}). */
export function pluralText(count, forms, lang) {
    var category;
    try {
        category = new Intl.PluralRules(lang || undefined).select(count);
    } catch (_e) {
        category = count === 1 ? 'one' : 'other';
    }
    var pattern = (forms && (forms[category] || forms.other)) || '';
    return String(pattern).replace('%(num)s', String(count));
}

function selected(form) {
    var items = form.elements.namedItem('issue');
    if (!items) return [];
    if (items instanceof Element) items = [items];
    return Array.prototype.filter.call(items, function (box) { return box.checked; });
}

function showCount(form, i18n) {
    var out = form.querySelector('[data-sp-bulk-count]');
    if (!out) return;
    var n = selected(form).length;
    out.textContent = n ? pluralText(n, i18n.selected, document.documentElement.lang) : i18n.none;
}

function showError(form, text) {
    var out = form.querySelector('[data-sp-bulk-error]');
    if (!out) return;
    out.textContent = text || '';
    out.hidden = !text;
}

/* Write the dates of the selected issues only, with the bulk update API; true when all were saved. */
async function saveOnly(boxes, startDate, dueDate) {
    var updates = {};
    if (startDate) updates.start_date = startDate;
    if (dueDate) updates.due_date = dueDate;
    var ids = boxes.map(function (box) { return parseInt(box.getAttribute('data-issue-id'), 10); });
    try {
        var res = await spFetch('/api/v1/issues/bulk-update/', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({issue_ids: ids, updates: updates})
        });
        if (!res.ok) return false;
        var data = await res.json();
        return !(data.failed && data.failed.length);
    } catch (_e) {
        return false;
    }
}

async function submit(form, i18n) {
    var boxes = selected(form);
    var startDate = form.elements.namedItem('start_date').value;
    var dueDate = form.elements.namedItem('due_date').value;
    if (!boxes.length) { showError(form, i18n.pickIssue); return; }
    if (!startDate && !dueDate) { showError(form, i18n.pickDate); return; }
    showError(form, '');
    var button = form.querySelector('[type="submit"]');
    var changes = boxes.map(function (box) { return dateChange(box.value, startDate, dueDate); });
    var result = await requestReschedule(button, {changes: changes, allowOnly: true, applyWhenSimple: true});
    if (result.action === 'applied') { window.location.reload(); return; }
    if (result.action !== 'only' && result.action !== 'simple') return;
    if (await saveOnly(boxes, startDate, dueDate)) { window.location.reload(); return; }
    showError(form, i18n.failed);
}

export function initIssueBulkDates() {
    var form = document.querySelector('[data-sp-bulk-dates]');
    if (!form) return;
    var i18n = readI18n(form, {selected: {}, none: '', pickIssue: '', pickDate: '', failed: ''});
    form.addEventListener('submit', function (e) {
        e.preventDefault();
        submit(form, i18n);
    });
    /* The row checkboxes sit outside the form (form=""), so listen on the document. */
    document.addEventListener('change', function (e) {
        var box = e.target;
        if (box && box.form === form && box.type === 'checkbox') showCount(form, i18n);
    });
}
