/* Meeting page, Transcript tab (pages/meetings/_transcript.html): links to passages, the player, search.

   - A link to a passage (#p34, on load or when the hash changes) scrolls to it, marks it
     (.sp-transcript-current, aria-current) and moves the focus there. A passage that is not
     loaded yet is fetched first: the "load more" item's URL with `through=34` answers every
     passage up to the end of the page that holds it, so nothing between is skipped.
   - Clicking a passage time with a player on the page seeks the player to the passage's
     `data-seek` seconds (its start plus the meeting's media offset) and plays; the link still
     marks the passage and updates the address.
   - The search form fetches the matching passages into the list instead of reloading the page;
     "Show in the transcript" on a match loads the whole transcript up to it and goes there.
   - "Load more" itself is htmx (hx-trigger "click, revealed"); after a swap the list's summary
     template is moved to the status line.
   - `?play=1#p34` (the play links of quotes on issue and wiki pages) also seeks the recording to
     passage 34 and starts it; when the browser does not let a page start playing by itself, the
     player stays at that time and the status line says to press Play. `play` then leaves the address.
   Without JavaScript the links are anchors, the search reloads the page with ?q= and the first
   200 passages are shown. */

const CURRENT = 'sp-transcript-current';

function root() {
    return document.querySelector('[data-sp-transcript]');
}

function list(box) {
    return box.querySelector('.sp-transcript-list');
}

function wantedNumber(hash) {
    const match = /^#p(\d+)$/.exec(hash || '');
    return match ? Number(match[1]) : null;
}

/* Move the first page's summary (<template data-sp-transcript-summary>) to the status line. */
function takeSummary(box) {
    const template = list(box).querySelector('template[data-sp-transcript-summary]');
    if (!template) return;
    const status = box.querySelector('[data-sp-transcript-status]');
    if (status) status.textContent = template.content.textContent.trim();
    template.remove();
}

function fail(box) {
    const status = box.querySelector('[data-sp-transcript-status]');
    if (status) status.textContent = box.getAttribute('data-error') || '';
}

async function fetchInto(box, url, apply) {
    const response = await window.fetch(url, { credentials: 'same-origin', headers: { 'HX-Request': 'true' } });
    if (response.redirected) {
        // The session ended and the answer is the sign-in page: let the browser go there.
        window.location.reload();
        return false;
    }
    if (!response.ok) {
        fail(box);
        return false;
    }
    const html = await response.text();
    apply(html);
    if (window.htmx) window.htmx.process(list(box));
    takeSummary(box);
    return true;
}

/**
 * Make *item* the current passage (.sp-transcript-current, aria-current); none when *item* is null.
 * @param {HTMLElement|null} item
 * @param {{focus?: boolean, scroll?: ScrollLogicalPosition|null}} [how] focus it (default yes) and scroll
 *   it to `scroll` ('center' by default, null for no scrolling). Review mode's follow uses it without focus.
 */
export function markCurrent(item, how = {}) {
    const { focus = true, scroll = 'center' } = how;
    document.querySelectorAll(`.${CURRENT}`).forEach((el) => {
        if (el === item) return;
        el.classList.remove(CURRENT);
        el.removeAttribute('aria-current');
    });
    if (!item) return;
    item.classList.add(CURRENT);
    item.setAttribute('aria-current', 'true');
    if (scroll) {
        const smooth = !window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        item.scrollIntoView({ block: scroll, behavior: smooth ? 'smooth' : 'auto' });
    }
    if (focus) item.focus({ preventScroll: true });
}

function mark(item) {
    markCurrent(item);
}

/* Show passage *number*, loading the pages before it when it is not in the list yet; the passage. */
async function reach(box, number) {
    let item = document.getElementById(`p${number}`);
    if (!item) {
        const more = list(box).querySelector('[data-sp-transcript-more]');
        if (!more || more.hasAttribute('data-sp-loading')) return null;
        more.setAttribute('data-sp-loading', '');
        const url = `${more.getAttribute('data-url')}&through=${number}`;
        let replaced = false;
        const done = await fetchInto(box, url, (html) => {
            // htmx's own "load more" may have swapped the item meanwhile: then keep its page and go on from there.
            if (!more.isConnected) return;
            more.outerHTML = html;
            replaced = true;
        });
        if (!done) return null;
        if (!replaced) return reach(box, number);
        item = document.getElementById(`p${number}`);
    }
    if (item) mark(item);
    return item;
}

/* Seek the recording to *item*'s time and play it (the play links of quotes); see the module docstring. */
function playFrom(box, item) {
    const player = document.querySelector('[data-sp-transcript-player]');
    const seek = item && item.getAttribute('data-seek');
    if (!player || seek === null || seek === undefined) return;
    const go = () => {
        player.currentTime = Number(seek);
        const playing = player.play();
        if (playing && playing.catch) {
            playing.catch(() => {
                const status = box.querySelector('[data-sp-transcript-status]');
                if (status) status.textContent = box.getAttribute('data-press-play') || '';
            });
        }
    };
    if (player.readyState >= 1) go();
    else player.addEventListener('loadedmetadata', go, { once: true });
}

function onTimeClick(event, box) {
    const link = event.target.closest('.sp-transcript-time');
    if (!link || !box.contains(link)) return;
    const item = link.closest('.sp-transcript-passage');
    const player = box.parentElement.querySelector('[data-sp-transcript-player]')
        || document.querySelector('[data-sp-transcript-player]');
    event.preventDefault();
    window.history.replaceState(null, '', link.getAttribute('href'));
    if (item) mark(item);
    const seek = link.getAttribute('data-seek');
    if (!player || seek === null) return;
    player.currentTime = Number(seek);
    const playing = player.play();
    if (playing && playing.catch) playing.catch(() => {});
}

async function search(box, form) {
    const input = form.querySelector('input[name="q"]');
    const q = input ? input.value.trim() : '';
    const clear = form.querySelector('[data-sp-transcript-clear]');
    const url = `${box.getAttribute('data-url')}?${new URLSearchParams(q ? { q } : { offset: '0' })}`;
    const done = await fetchInto(box, url, (html) => { list(box).innerHTML = html; });
    if (!done) return;
    if (clear) clear.hidden = !q;
    const address = new URL(window.location.href);
    address.hash = '';
    if (q) address.searchParams.set('q', q); else address.searchParams.delete('q');
    window.history.replaceState(null, '', address.toString());
}

async function showInContext(box, number) {
    const form = box.querySelector('[data-sp-transcript-search]');
    const input = form && form.querySelector('input[name="q"]');
    if (input) input.value = '';
    const url = `${box.getAttribute('data-url')}?offset=0&through=${number}`;
    const done = await fetchInto(box, url, (html) => { list(box).innerHTML = html; });
    if (!done) return;
    const clear = box.querySelector('[data-sp-transcript-clear]');
    if (clear) clear.hidden = true;
    const address = new URL(window.location.href);
    address.searchParams.delete('q');
    address.hash = `p${number}`;
    window.history.replaceState(null, '', address.toString());
    const item = document.getElementById(`p${number}`);
    if (item) mark(item);
}

export function initTranscript() {
    const box = root();
    if (!box) return;
    takeSummary(box);
    box.addEventListener('click', (event) => {
        const context = event.target.closest('[data-sp-transcript-context]');
        if (context) {
            event.preventDefault();
            showInContext(box, Number(context.getAttribute('data-sp-transcript-context')));
            return;
        }
        const clear = event.target.closest('[data-sp-transcript-clear]');
        if (clear) {
            event.preventDefault();
            const input = box.querySelector('[data-sp-transcript-search] input[name="q"]');
            if (input) input.value = '';
            search(box, box.querySelector('[data-sp-transcript-search]'));
            return;
        }
        onTimeClick(event, box);
    });
    const form = box.querySelector('[data-sp-transcript-search]');
    if (form) {
        form.addEventListener('submit', (event) => {
            event.preventDefault();
            search(box, form);
        });
    }
    document.body.addEventListener('htmx:afterSettle', (event) => {
        if (box.contains(event.target) || event.target === document.body) takeSummary(box);
    });
    window.addEventListener('hashchange', () => {
        const number = wantedNumber(window.location.hash);
        if (number !== null) reach(box, number);
    });
    const first = wantedNumber(window.location.hash);
    if (first === null) return;
    const address = new URL(window.location.href);
    const play = address.searchParams.get('play') === '1';
    if (play) {
        address.searchParams.delete('play');
        window.history.replaceState(null, '', address.toString());
    }
    reach(box, first).then((item) => {
        if (play && item) playFrom(box, item);
    });
}
