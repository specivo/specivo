/* Ask the reschedule preview dialog about a date change and wait for its answer.

   The dialog itself (modules/reschedule-preview.js, in app.js) listens for
   `sp:reschedule-preview` on the document; this helper only sends the
   request and resolves with the `sp:reschedule-result` answer, so either
   bundle can use it. See the module for the request fields and the answers. */

export var REQUEST_EVENT = 'sp:reschedule-preview';
export var RESULT_EVENT = 'sp:reschedule-result';

/**
 * Send *request* ({changes, mode, allowShift, allowOnly, skipWhenSimple, applyWhenSimple})
 * from *source* (the element focus returns to) and resolve with the answer's detail:
 * {action: 'applied' | 'only' | 'simple' | 'cancelled', mode, plan}.
 * Without the dialog on the page it resolves {action: 'simple'} at once, so a page
 * that does not include it keeps saving as before.
 */
export function requestReschedule(source, request) {
    return new Promise(function (resolve) {
        var answered = false;
        function onResult(event) {
            answered = true;
            source.removeEventListener(RESULT_EVENT, onResult);
            resolve(event.detail || {action: 'cancelled'});
        }
        source.addEventListener(RESULT_EVENT, onResult);
        source.dispatchEvent(new CustomEvent(REQUEST_EVENT, {bubbles: true, detail: request}));
        if (!answered && !document.querySelector('[data-sp-rsp-dialog]')) {
            source.removeEventListener(RESULT_EVENT, onResult);
            resolve({action: 'simple'});
        }
    });
}

/** The change of one issue's dates: only the dates given (a non-empty string) are sent. */
export function dateChange(issueKey, startDate, dueDate) {
    var change = {issue: issueKey};
    if (startDate) change.start_date = startDate;
    if (dueDate) change.due_date = dueDate;
    return change;
}
