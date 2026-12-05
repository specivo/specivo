/**
 * "Copy as text" in the Context panel (issue page Context tab, wiki page Context block).
 *
 * The panel renders the compact text of its context pack in a hidden, read-only textarea
 * (data-sp-context-text). A press on the button (data-sp-context-copy) copies it with the Clipboard
 * API and says so in the panel's status line. Where the clipboard is not available (an insecure
 * origin, a denied permission) the textarea is shown with its text selected, and the status line asks
 * the reader to copy it themselves. The messages come translated in the button's data-msg-* attributes.
 * One listener on the document, so panels swapped in by htmx need no wiring.
 */

import { announce, writeClipboard } from '../lib/clipboard';

async function copyFrom(button) {
    const panel = button.closest('.sp-context-panel');
    const area = panel ? panel.querySelector('[data-sp-context-text]') : null;
    if (!area) return;
    const status = panel.querySelector('[data-sp-context-copy-status]');
    if (await writeClipboard(area.value)) {
        announce(status, button.getAttribute('data-msg-copied'));
        return;
    }
    area.hidden = false;
    area.focus();
    area.select();
    announce(status, button.getAttribute('data-msg-manual'));
}

export function initContextCopy() {
    document.addEventListener('click', (event) => {
        const target = event.target;
        const button = target && target.closest ? target.closest('[data-sp-context-copy]') : null;
        if (!button) return;
        event.preventDefault();
        copyFrom(button);
    });
}
