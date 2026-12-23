/**
 * The meeting's speech panel (pages/meetings/_speech_panel.html) refreshes itself: its status part
 * polls (outerHTML every few seconds) and the whole panel loads again once the jobs ended. Neither
 * refresh may pull the page from under the person using it:
 *
 * - while a dialog of the panel is open (the restricted-meeting confirmation, the import), a
 *   refresh is skipped: the next poll tries again, and a skipped reload of the whole panel runs
 *   when the dialog closes;
 * - the control that had focus gets it back after the swap (found again by its data-testid), and
 *   "How was this transcript made" stays open if it was.
 *
 * - a poll answered with an error (the meeting gone, access lost, the server down) stops polling:
 *   the status part becomes a note asking to reload the page.
 *
 * A start (Transcribe, Convert: a form) is left to swap-focus.js, which moves focus to the panel's
 * message instead.
 */

const PANEL = 'sp-speech-panel';
const ENDED = 'sp-speech-ended';

function isRefresh(detail) {
    const target = detail && detail.target;
    if (!target || !(target.id === PANEL || target.hasAttribute('data-sp-speech-polling'))) return false;
    const elt = detail.requestConfig && detail.requestConfig.elt;
    return !(elt && elt.tagName === 'FORM');
}

export function initSpeechPanel() {
    let restore = null;
    let reloadSkipped = false;

    document.addEventListener('htmx:beforeSwap', (event) => {
        const detail = event.detail;
        if (!isRefresh(detail)) return;
        const panel = document.getElementById(PANEL);
        const dialog = panel && panel.querySelector('dialog[open]');
        if (dialog) {
            detail.shouldSwap = false;
            if (detail.target.id === PANEL && !reloadSkipped) {
                reloadSkipped = true;
                dialog.addEventListener('close', () => {
                    reloadSkipped = false;
                    document.body.dispatchEvent(new CustomEvent(ENDED, { bubbles: true }));
                }, { once: true });
            }
            return;
        }
        const active = document.activeElement;
        const made = panel && panel.querySelector('[data-testid="speech-made"]');
        restore = {
            focus: active && detail.target.contains(active) ? active.getAttribute('data-testid') : null,
            madeOpen: Boolean(made && made.open),
        };
    });

    // Removing the polling element is also what stops htmx's interval.
    document.addEventListener('htmx:responseError', (event) => {
        const elt = event.detail && event.detail.elt;
        if (!elt || !elt.isConnected || !elt.hasAttribute('data-sp-speech-polling')) return;
        const note = document.createElement('p');
        note.className = 'sp-speech-hint';
        note.setAttribute('data-testid', 'speech-stale');
        note.textContent = elt.getAttribute('data-sp-speech-stale') || '';
        elt.replaceWith(note);
    });

    document.addEventListener('htmx:afterSettle', () => {
        if (!restore) return;
        const { focus, madeOpen } = restore;
        restore = null;
        const panel = document.getElementById(PANEL);
        if (!panel) return;
        const made = panel.querySelector('[data-testid="speech-made"]');
        if (made && madeOpen) made.open = true;
        if (focus) {
            const again = panel.querySelector(`[data-testid="${CSS.escape(focus)}"]`);
            if (again) again.focus();
        }
    });
}
