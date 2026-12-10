/* Generic modal open/close via data attributes (CSP-safe).

   [data-open-modal="id"] opens the element with that id, [data-close-modal="id"] closes it, and
   a click on a [data-modal-backdrop] element itself closes it. A native <dialog> is opened with
   showModal(), so the browser keeps Tab inside it and Escape closes it; a click on its backdrop
   (the dialog element itself, outside its content) closes it too. Other elements are shown and
   hidden with display. */
function isDialog(el) {
    return typeof HTMLDialogElement !== 'undefined' && el instanceof HTMLDialogElement;
}

function open(el, opener) {
    if (isDialog(el)) {
        if (!el.open) el.showModal();
        el.spOpener = opener;
        el.dispatchEvent(new CustomEvent('sp:modal-open', { detail: { opener } }));
        return;
    }
    el.style.display = 'flex';
}

function close(el) {
    if (isDialog(el)) {
        if (el.open) el.close();
        return;
    }
    el.style.display = 'none';
}

export function initModal() {
    document.addEventListener('click', function (e) {
        var opener = e.target.closest('[data-open-modal]');
        if (opener) {
            var el = document.getElementById(opener.getAttribute('data-open-modal'));
            if (el) open(el, opener);
            return;
        }
        var closer = e.target.closest('[data-close-modal]');
        if (closer) {
            var cel = document.getElementById(closer.getAttribute('data-close-modal'));
            if (cel) close(cel);
            return;
        }
        /* Backdrop click to close */
        if (e.target.hasAttribute && e.target.hasAttribute('data-modal-backdrop')) {
            e.target.style.display = 'none';
        } else if (isDialog(e.target) && e.target.hasAttribute('data-modal-light-dismiss')) {
            close(e.target);
        }
    });
    /* A closed dialog gives the focus back to what opened it. */
    document.addEventListener('close', function (e) {
        var el = e.target;
        if (!isDialog(el) || !el.spOpener) return;
        if (el.spOpener.isConnected && typeof el.spOpener.focus === 'function') el.spOpener.focus();
        el.spOpener = null;
    }, true);
}
