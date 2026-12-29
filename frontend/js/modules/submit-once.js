/* A form that makes something each time it is sent (data-sp-submit-once): a second click while the answer is
   on its way does nothing. The server refuses a second one too (specivo/web/form_once.py). */

export function initSubmitOnce() {
    document.querySelectorAll('form[data-sp-submit-once]').forEach(function (form) {
        let sent = false;
        form.addEventListener('submit', function (event) {
            if (event.defaultPrevented) return;
            if (sent) {
                event.preventDefault();
                return;
            }
            sent = true;
        });
        // Back to the page as it was left: the form can be sent again.
        window.addEventListener('pageshow', function (event) {
            if (event.persisted) sent = false;
        });
    });
}
