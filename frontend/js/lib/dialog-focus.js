/* Keyboard behaviour for an Alpine-driven modal dialog: `x-dialog="showCreate"` on the
   element with role="dialog".

   While the expression is true the dialog takes the focus (its [autofocus] field, else its first
   field), Tab and Shift+Tab stay inside it, and Escape presses its close button
   ([data-dialog-close], else .sp-modal-close), so each dialog keeps closing through its own
   code. When the expression turns false the focus goes back to the control that opened the
   dialog. The expression is only read, never written, so it works with the Alpine CSP build.

   Open dialogs form a stack: only the one opened last answers keys and pulls stray focus back,
   so a dialog opened from another one does not fight it for the focus. */

const FOCUSABLE = [
    'a[href]', 'button', 'input', 'select', 'textarea', 'summary',
    '[tabindex]', '[contenteditable="true"]'
].join(',');

/* How long after a press the pressed control still counts as the opener. */
const PRESS_FRESH_MS = 1000;

const openDialogs = [];

/* Safari does not focus a button on click, so a control pressed just before the dialog opened
   stands in as the opener. */
let lastPress = null;

function isShown(el) {
    return el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
}

/* Of a radio group only one button is a Tab stop: the checked one, or the first if none is. */
function isRadioStop(el, dialog) {
    if (el.type !== 'radio' || !el.name) return true;
    const group = Array.from(dialog.querySelectorAll('input[type="radio"]'))
        .filter((r) => r.name === el.name && !r.disabled);
    const checked = group.find((r) => r.checked);
    return el === (checked || group[0]);
}

/** The elements of `dialog` that Tab stops on, in document order. */
export function tabStops(dialog) {
    return Array.from(dialog.querySelectorAll(FOCUSABLE)).filter((el) => (
        !el.disabled
        && el.tabIndex >= 0
        && el.type !== 'hidden'
        && isRadioStop(el, dialog)
        && (isShown(el) || isShown(el.closest('label') || el))
    ));
}

function closeButton(dialog) {
    return dialog.querySelector('[data-dialog-close]') || dialog.querySelector('.sp-modal-close');
}

/* The field a dialog opens on: its [autofocus] field, else its first stop that is not the close
   button (which comes first in the markup but is rarely what the reader wants). */
function firstField(dialog) {
    const auto = dialog.querySelector('[autofocus]');
    if (auto && !auto.disabled && isShown(auto)) return auto;
    const stops = tabStops(dialog);
    return stops.find((el) => el !== closeButton(dialog)) || stops[0] || dialog;
}

function focusInto(dialog) {
    const target = firstField(dialog);
    if (target === dialog && !dialog.hasAttribute('tabindex')) dialog.setAttribute('tabindex', '-1');
    target.focus();
}

/* Tab from the last stop goes to the first, Shift+Tab from the first to the last; from outside
   the dialog (the focus fell to the page after a click on empty dialog space) it enters it. */
function keepTabInside(dialog, event) {
    const stops = tabStops(dialog);
    if (!stops.length) {
        event.preventDefault();
        return;
    }
    const first = stops[0];
    const last = stops[stops.length - 1];
    const active = document.activeElement;
    if (event.shiftKey && (active === first || !dialog.contains(active))) {
        event.preventDefault();
        last.focus();
    } else if (!event.shiftKey && (active === last || !dialog.contains(active))) {
        event.preventDefault();
        first.focus();
    }
}

function topDialog() {
    return openDialogs[openDialogs.length - 1] || null;
}

/* Keys are heard on the document, so Escape and Tab still work after a click on empty dialog
   space has dropped the focus to the page. */
function onKeydown(event) {
    lastPress = null;
    const dialog = topDialog();
    if (!dialog) return;
    if (event.key === 'Escape') {
        if (event.isComposing || event.keyCode === 229) return;
        const button = closeButton(dialog);
        if (button) {
            event.preventDefault();
            event.stopPropagation();
            button.click();
        }
    } else if (event.key === 'Tab') {
        keepTabInside(dialog, event);
    }
}

/* Focus that lands outside the open dialog (a screen reader jump, a click on the page behind)
   is brought back in. */
function onFocusIn(event) {
    const dialog = topDialog();
    if (dialog && !dialog.contains(event.target)) focusInto(dialog);
}

function onPointerDown(event) {
    const control = event.target instanceof Element ? event.target.closest(FOCUSABLE) : null;
    lastPress = control ? { control, at: performance.now() } : null;
}

let listening = false;

function listen() {
    if (listening) return;
    listening = true;
    document.addEventListener('keydown', onKeydown);
    document.addEventListener('focusin', onFocusIn);
    document.addEventListener('pointerdown', onPointerDown, true);
}

function pressedJustNow() {
    if (!lastPress || performance.now() - lastPress.at > PRESS_FRESH_MS) return null;
    return lastPress.control;
}

export function dialogDirective(el, { expression }, { effect, evaluateLater, cleanup, Alpine }) {
    const readOpen = evaluateLater(expression);
    let open = false;
    let opener = null;
    listen();

    function show() {
        let active = document.activeElement;
        if (!active || active === document.body) active = pressedJustNow();
        opener = active && active.isConnected && !el.contains(active) ? active : null;
        openDialogs.push(el);
        /* x-show reveals the dialog in the same tick; focus once it is laid out, unless the
           reader has already moved into it. */
        Alpine.nextTick(() => requestAnimationFrame(() => {
            if (open && topDialog() === el && !el.contains(document.activeElement)) focusInto(el);
        }));
    }

    function hide() {
        const index = openDialogs.indexOf(el);
        if (index !== -1) openDialogs.splice(index, 1);
        const back = opener;
        opener = null;
        const active = document.activeElement;
        const focusLost = !active || active === document.body || el.contains(active);
        if (back && back.isConnected && focusLost) back.focus();
    }

    effect(() => readOpen((value) => {
        const next = Boolean(value);
        if (next === open) return;
        open = next;
        if (open) show();
        else hide();
    }));
    cleanup(() => {
        if (open) {
            open = false;
            hide();
        }
    });
}
