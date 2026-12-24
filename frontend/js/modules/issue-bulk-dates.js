/* Bulk date change on the issue list (pages/issues/list.html, form [data-sp-bulk-dates]).

   The rows' checkboxes belong to the form (form="sp-bulk-dates", name
   "issue", the issue key as value and its id in data-issue-id). Submitting
   sends every selected issue, with the dates typed (a blank date is kept),
   through the reschedule preview dialog: when nothing else moves it applies
   at once, otherwise the person sees the plan. "Change only the selected
   issues" writes the dates with the bulk update API and leaves the
   followers alone. The page reloads after a change and says what was saved
   ("Dates saved: N issues moved.", modules/page-notice.js). */
import {readI18n} from '../components/header-timer';
import {plural} from '../lib/plural';
import {reloadWithNotice} from '../lib/page-notice';
import {dateChange, requestReschedule, savedNotice} from '../lib/reschedule';

/* The row checkboxes of *form* (the issue table's, tied to it by form=""). */
function rowBoxes(form) {
    var items = form.elements.namedItem('issue');
    if (!items) return [];
    if (items instanceof Element) items = [items];
    return Array.prototype.filter.call(items, function (box) { return box.type === 'checkbox'; });
}

function selected(form) {
    return rowBoxes(form).filter(function (box) { return box.checked; });
}

/* The toolbar shown while rows are ticked (hidden with none), its count
   line, and "select all" ticked, cleared or mixed to match the rows. With
   *announce*, the live region outside the toolbar says the new count when
   it changed (*state* keeps the last one); it is not written on load, so a
   restored selection is not read out, and an unrelated htmx swap stays quiet. */
function showCount(form, i18n, state, announce) {
    var boxes = rowBoxes(form);
    var n = selected(form).length;
    var changed = n !== state.count;
    state.count = n;
    var text = n ? plural(n, i18n.selected, document.documentElement.lang) : i18n.none;
    var out = form.querySelector('[data-sp-bulk-count]');
    if (out) out.textContent = text;
    var wasHidden = form.hidden;
    var hadFocus = form.contains(document.activeElement);
    var all = document.querySelector('input[data-select-all="issue"][form="' + form.id + '"]');
    form.hidden = n === 0;
    if (form.hidden && !wasHidden) {
        showError(form, '');
        /* Hiding the field that has focus would drop it to the page top. */
        if (hadFocus && all) all.focus();
    }
    var live = document.querySelector('[data-sp-bulk-live]');
    /* The first tick also says where the toolbar is: it sits above the rows. */
    if (live && announce && changed) live.textContent = wasHidden && n ? text + ' ' + i18n.where : text;
    if (all) {
        all.checked = n > 0 && n === boxes.length;
        all.indeterminate = n > 0 && n < boxes.length;
    }
}

/* Show *text* (or clear it); the date fields point to it while it is shown. */
function showError(form, text) {
    var out = form.querySelector('[data-sp-bulk-error]');
    if (!out) return;
    out.textContent = text || '';
    form.querySelectorAll('[data-sp-bulk-field]').forEach(function (field) {
        if (text) field.setAttribute('aria-describedby', out.id);
        else field.removeAttribute('aria-describedby');
    });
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
    /* The reloaded page confirms the save (lib/page-notice.js). */
    var notice = savedNotice(result, i18n.saved);
    if (result.action === 'applied') { reloadWithNotice(notice); return; }
    if (result.action !== 'only' && result.action !== 'simple') return;
    if (await saveOnly(boxes, startDate, dueDate)) { reloadWithNotice(notice); return; }
    showError(form, i18n.failed);
}

export function initIssueBulkDates() {
    var form = document.querySelector('[data-sp-bulk-dates]');
    if (!form) return;
    var i18n = readI18n(form, {selected: {}, none: '', where: '', pickIssue: '', pickDate: '', failed: '', saved: ''});
    var state = {count: 0};
    form.addEventListener('submit', function (e) {
        e.preventDefault();
        submit(form, i18n);
    });
    /* The row checkboxes sit outside the form (form=""), so listen on the document.
       initSelectAll (app.js) registers its listener first, so "select all" has
       ticked the rows by the time this one counts them. */
    document.addEventListener('change', function (e) {
        var box = e.target;
        if (box && box.form === form && box.type === 'checkbox') showCount(form, i18n, state, true);
    });
    /* A filter or page change swaps the rows (and their ticks) out: count again. */
    document.body.addEventListener('htmx:afterSwap', function () { showCount(form, i18n, state, true); });
    /* The browser may restore ticks on Back: match the toolbar to them, quietly. */
    showCount(form, i18n, state, false);
    window.addEventListener('pageshow', function () { showCount(form, i18n, state, false); });
}
