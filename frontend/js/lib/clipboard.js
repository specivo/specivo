/**
 * Clipboard helpers shared by the copy buttons ("Copy as text" in the Context panel, the calendar
 * feed address).
 *
 * writeClipboard(text): true when the Clipboard API took the text; false where it is not available
 * (an insecure origin, a denied permission), so the caller can fall back to selecting the text.
 * announce(status, text): puts *text* in a live region (role="status") for a few seconds. The region
 * is cleared first, so pressing the button again announces the message again.
 */

const STATUS_MS = 4000;
const timers = new WeakMap();

export async function writeClipboard(text) {
    if (!navigator.clipboard || !window.isSecureContext) return false;
    try {
        await navigator.clipboard.writeText(text);
        return true;
    } catch (_e) {
        return false;
    }
}

export function announce(status, text) {
    if (!status) return;
    status.textContent = '';
    if (text) requestAnimationFrame(() => { status.textContent = text; });
    clearTimeout(timers.get(status));
    timers.set(status, setTimeout(() => { status.textContent = ''; }, STATUS_MS));
}
