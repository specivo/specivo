/**
 * Keeps keyboard focus after a block that swaps itself (htmx outerHTML) on a button press.
 *
 * The Links block (Confirm / Reject a concept), the Possibly related block (Accept / Dismiss a
 * suggestion) and the Context panel (Accept / Dismiss, Show more) replace themselves, and the pressed
 * button with them. Focus would fall back to the
 * page. Instead it moves to the block's message ("Confirmed.", a refusal), marked
 * data-sp-swap-focus with tabindex="-1", which a screen reader then reads (the Context panel marks
 * the heading of the section "Show more" grew); without one, to the block itself. The glossary's
 * concept page does the same for its aliases (focus back on the alias field), its mentions
 * (Reject), its merge panel and the concept itself (Promote, Merge). The meeting's Summary and
 * outcomes panel does it for its proposals (Accept, Edit and accept, Reject, Accept all); its Cancel
 * is a button, not a form, and says so with data-sp-swap-focus-from. The meeting's speech panel
 * does it for Transcribe and Convert (and their confirmation dialog). When the request fails, focus
 * goes back to the pressed button. A target that is focusable already (a field, a button) keeps
 * its own tabindex; the template gives it tabindex="0" so none is added.
 */

const BLOCKS = '.sp-backlinks-block, .sp-suggestions, .sp-context-panel, '
    + '.sp-glossary-aliases, .sp-glossary-mentions, .sp-glossary-merge, .sp-glossary-concept, '
    + '.sp-summary-panel, .sp-speech';

export function initSwapFocus() {
    let scope = null;
    let scopeElt = null;
    let pressed = null;
    // Another request settling meanwhile (a status poll of the same page) must not use up the scope.
    const ours = (event) => {
        const elt = event.detail && (event.detail.requestConfig ? event.detail.requestConfig.elt : event.detail.elt);
        return Boolean(scope) && elt === scopeElt;
    };
    document.addEventListener('htmx:beforeRequest', (event) => {
        const elt = event.detail && event.detail.elt;
        const block = elt && elt.closest ? elt.closest(BLOCKS) : null;
        const swaps = elt && (elt.tagName === 'FORM' || elt.hasAttribute('data-sp-swap-focus-from'));
        if (!(block && swaps)) return;
        scope = block.parentElement;
        scopeElt = elt;
        // Still the pressed button here: hx-disabled-elt disables it after this event.
        pressed = document.activeElement;
    });
    // A failed request (network error, 4xx/5xx) swaps nothing and htmx enables the buttons
    // again: give focus back to the button that was pressed, which lost it when disabled.
    document.addEventListener('htmx:afterRequest', (event) => {
        if (!ours(event) || (event.detail && event.detail.successful)) return;
        scope = null;
        const button = pressed;
        pressed = null;
        if (button && button.isConnected && !button.disabled
            && (document.activeElement === document.body || document.activeElement === button)) {
            button.focus();
        }
    });
    document.addEventListener('htmx:afterSettle', (event) => {
        if (!ours(event)) return;
        const container = scope;
        scope = null;
        const block = container.querySelector(BLOCKS);
        if (!block) return;
        const target = block.querySelector('[data-sp-swap-focus]') || block;
        if (!target.hasAttribute('tabindex')) target.setAttribute('tabindex', '-1');
        target.focus();
    });
}
