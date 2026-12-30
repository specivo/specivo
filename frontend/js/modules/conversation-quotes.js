/* The Conversations block of an issue or a wiki page (pages/conversations/_quotes_block.html, loaded by htmx).

   "Show more" on a quote longer than 600 characters swaps its start for the whole of it and back;
   the button says which (aria-expanded and its label) and keeps the focus. "Show more quotes" is replaced by the
   next ones, and the first of them takes the focus. */

export function initConversationQuotes() {
    document.addEventListener('click', (event) => {
        const button = event.target.closest('[data-sp-quote-more]');
        if (!button) return;
        const quote = button.closest('.sp-quote');
        const full = quote && quote.querySelector('[data-sp-quote-full]');
        const short = quote && quote.querySelector('[data-sp-quote-short]');
        if (!full || !short) return;
        const open = button.getAttribute('aria-expanded') !== 'true';
        full.hidden = !open;
        short.hidden = open;
        button.setAttribute('aria-expanded', open ? 'true' : 'false');
        button.textContent = button.getAttribute(open ? 'data-label-less' : 'data-label-more') || '';
    });
    let before = null; // the quote above the "Show more quotes" that was pressed
    document.addEventListener('htmx:beforeSwap', (event) => {
        const next = event.target.closest && event.target.closest('.sp-quote-next');
        before = next && next.contains(document.activeElement) ? next.previousElementSibling : null;
    });
    document.addEventListener('htmx:afterSettle', () => {
        const link = before && before.nextElementSibling && before.nextElementSibling.querySelector('a, button');
        before = null;
        if (link) link.focus();
    });
}
