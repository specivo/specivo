/* Confirm dialog via data-confirm attribute (CSP-safe, replaces inline onclick="return confirm(...)") */

/** Ask the reader to confirm *message*; true when they did (or when there is nothing to ask). */
export function askConfirm(message) {
    if (!message) return true;
    return window.confirm(message);
}

export function initConfirmDialog() {
    document.addEventListener('click', function (e) {
        var btn = e.target.closest('[data-confirm]');
        if (!btn) return;
        var msg = btn.getAttribute('data-confirm');
        if (!window.confirm(msg)) {
            e.preventDefault();
            e.stopImmediatePropagation();
        }
    });
}
