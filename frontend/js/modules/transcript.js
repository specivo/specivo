/* Meeting page, Transcript tab (pages/meetings/_transcript.html): links to passages, the player, search.

   - A link to a passage (#p34, on load or when the hash changes) scrolls to it, marks it
     (.sp-transcript-current, aria-current) and moves the focus there. A passage that is not
     loaded yet is fetched first: the "load more" item's URL with `through=34` answers every
     passage up to the end of the page that holds it, so nothing between is skipped.
   - Clicking a passage time with a player on the page seeks the player to the passage's
     `data-seek` seconds (its start plus the meeting's media offset) and plays; the link still
     marks the passage and updates the address. With a player that time is the passage's play
     button ("Play from 0:14").
   - A click anywhere else on a passage row does the same, without scrolling the row: not in review
     mode, not on a link, button or other control inside the row (PASSAGE_CONTROLS), not with Shift,
     Ctrl, Cmd or Alt held (those select passages), and not while text is selected or when the click
     ends a drag or clears a selection (the selection toolbar keeps working). It waits ROW_JUMP_DELAY
     for a second click: a double click selects a word and does not jump.
   - The search form fetches the matching passages into the list instead of reloading the page;
     "Show in the transcript" on a match loads the whole transcript up to it and goes there.
   - The next page loads through one function, loadNextPage(): when the "load more" item scrolls into
     view or its button is pressed, when follow mode (transcript-player.js) plays past the loaded
     passages, and when Down (transcript-review.js) leaves the last loaded one. A call while a page is
     loading waits for that page instead of asking for it again. A loaded page replaces the item with
     its passages and the next item, then `sp:transcript-loaded` bubbles from the list. The first
     page's summary template is moved to the status line.
   - `?play=1#p34` (the play links of quotes on issue and wiki pages) also seeks the recording to
     passage 34 and starts it; when the browser does not let a page start playing by itself, the
     player stays at that time and the status line says to press Play. `play` then leaves the address.
   Without JavaScript the links are anchors, the search reloads the page with ?q= and the first
   200 passages are shown. */

const CURRENT = 'sp-transcript-current';

/** What inside a passage row has a click of its own: a click there is never the row's (the row's jump
    here, selecting the passage in transcript-select.js). */
export const PASSAGE_CONTROLS = 'a, button, input, select, textarea, label, summary, [data-sp-passage-tools], '
    + '.sp-review-editor, .sp-review-tools, [data-sp-cite-panel], [data-sp-select-passage-menu], '
    + '[contenteditable="true"]';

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
    let response;
    try {
        response = await window.fetch(url, { credentials: 'same-origin', headers: { 'HX-Request': 'true' } });
    } catch (_e) {
        fail(box);
        return false;
    }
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
    watchMore(box);
    list(box).dispatchEvent(new CustomEvent('sp:transcript-loaded', { bubbles: true }));
    return true;
}

// ---------------------------------------------------------------------------
// The next page
// ---------------------------------------------------------------------------

/** The page in flight (a promise of whether passages were added) with its "load more" item, and the
    observer of that item. */
const paging = { loading: null, item: null, observer: null };

function moreItem(box) {
    return list(box).querySelector('[data-sp-transcript-more]');
}

/** Whether passages remain to load after the ones in the list. */
export function hasNextPage(box) {
    return Boolean(box && moreItem(box));
}

/* Load the next page when the "load more" item scrolls into view (what htmx's "revealed" did). Not while
   its button has the focus (tabbing to it scrolls it into view): then the press loads it, or the focus
   leaving it does, so the focus never jumps on by itself (WCAG 3.2.1). */
function onReveal(box, entries) {
    if (!entries.some((entry) => entry.isIntersecting)) return;
    const more = moreItem(box);
    const button = more && more.querySelector('button');
    if (button && document.activeElement === button) {
        button.addEventListener('focusout', () => { if (button.isConnected) loadNextPage(box); }, { once: true });
        return;
    }
    loadNextPage(box);
}

function watchMore(box) {
    if (!window.IntersectionObserver) return;
    if (!paging.observer) paging.observer = new IntersectionObserver((entries) => onReveal(box, entries));
    paging.observer.disconnect();
    const more = moreItem(box);
    if (more) paging.observer.observe(more);
}

/* Where the focus goes when the focused "load more" button is replaced: the first passage the page
   brought, else the next "load more" button, else the passage before it; never <body>. */
function refocusAfter(box, before, added) {
    const next = moreItem(box);
    const target = (added && added.matches('.sp-transcript-passage') && added)
        || (next && next.querySelector('button'))
        || (before && before.matches('.sp-transcript-passage') && before);
    if (target) target.focus();
}

/**
 * Load the page after the passages in the list, in place of its "load more" item.
 * While a page is loading, every call answers that page's promise: nothing is asked twice. A load whose
 * item a search or "Show in the transcript" has replaced meanwhile is not waited for: the new list's item
 * loads. The promise never rejects.
 * @param {HTMLElement} box the transcript ([data-sp-transcript])
 * @param {{through?: number|null}} [options] `through`: load every passage up to the end of the page that
 *   holds this passage number (a link to a late passage), not just one page
 * @returns {Promise<boolean>} whether passages were added (false at the end or when the request failed)
 */
export function loadNextPage(box, options = {}) {
    if (paging.loading && paging.item && paging.item.isConnected) return paging.loading;
    const more = box ? moreItem(box) : null;
    if (!more) return Promise.resolve(false);
    const { through = null } = options;
    const base = more.getAttribute('data-url') || '';
    const url = through === null ? base : `${base}&through=${through}`;
    // The button had the focus: once it is replaced, the focus goes on (refocusAfter).
    const button = more.querySelector('button');
    more.setAttribute('data-sp-loading', '');
    let added = null;
    let before = null;
    let refocus = false;
    const loading = fetchInto(box, url, (html) => {
        // A search or "Show in the transcript" replaced the list meanwhile: its own page stands.
        if (!more.isConnected) return;
        refocus = Boolean(button) && document.activeElement === button;
        before = more.previousElementSibling;
        more.outerHTML = html;
        added = before ? before.nextElementSibling : list(box).firstElementChild;
    }).then((done) => {
        if (refocus) refocusAfter(box, before, added);
        return done && Boolean(added && added.matches('.sp-transcript-passage'));
    }).catch(() => {
        fail(box);
        return false;
    }).finally(() => {
        if (paging.loading === loading) {
            paging.loading = null;
            paging.item = null;
        }
        if (more.isConnected) more.removeAttribute('data-sp-loading');
    });
    paging.loading = loading;
    paging.item = more;
    return loading;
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

/**
 * The passage after *item*, the last loaded one, once the next page is in (Down in review mode).
 * @param {HTMLElement} box the transcript
 * @param {HTMLElement} item
 * @returns {Promise<HTMLElement|null>} null at the end, when the page did not load, or when the reader
 *   moved the focus while it loaded (the focus then stays where they put it)
 */
export async function loadPassageAfter(box, item) {
    const focused = document.activeElement;
    if (!await loadNextPage(box) || document.activeElement !== focused || !item.isConnected) return null;
    const next = item.nextElementSibling;
    return next && next.matches('.sp-transcript-passage') ? next : null;
}

/* Show passage *number*, loading the pages before it when it is not in the list yet; the passage. */
async function reach(box, number) {
    let item = document.getElementById(`p${number}`);
    while (!item && hasNextPage(box)) {
        // A page already loading (scrolling, follow mode) is awaited first; then ours goes up to *number*.
        const joined = paging.loading !== null;
        if (!await loadNextPage(box, { through: number })) return null;
        item = document.getElementById(`p${number}`);
        if (!joined) break;
    }
    if (item) mark(item);
    return item;
}

/* Seek the recording to *item*'s time and play it (the play links of quotes); see the module docstring. */
function playFrom(box, item) {
    const player = document.querySelector('[data-sp-transcript-player]');
    const seek = item && item.getAttribute('data-seek');
    if (!player || seek === null || seek === undefined) return;
    const go = () => seekAndPlay(player, seek, () => {
        const status = box.querySelector('[data-sp-transcript-status]');
        if (status) status.textContent = box.getAttribute('data-press-play') || '';
    });
    if (player.readyState >= 1) go();
    else player.addEventListener('loadedmetadata', go, { once: true });
}

function playerFor(box) {
    return box.parentElement.querySelector('[data-sp-transcript-player]')
        || document.querySelector('[data-sp-transcript-player]');
}

/* Seek *player* to *seek* seconds (a data-seek value) and play; nothing without either. *refused* runs
   when the browser does not let the page start playing. */
function seekAndPlay(player, seek, refused = () => {}) {
    if (!player || seek === null || seek === undefined) return;
    player.currentTime = Number(seek);
    const playing = player.play();
    if (playing && playing.catch) playing.catch(refused);
}

/** Whether a click on a passage time was handled (it was one). */
function onTimeClick(event, box) {
    const link = event.target.closest('.sp-transcript-time');
    if (!link || !box.contains(link)) return false;
    const item = link.closest('.sp-transcript-passage');
    event.preventDefault();
    window.history.replaceState(null, '', link.getAttribute('href'));
    if (item) mark(item);
    seekAndPlay(playerFor(box), link.getAttribute('data-seek'));
    return true;
}

/** Whether text is selected on the page (a drag over the words, a double click on one). */
function textSelected() {
    const selection = window.getSelection();
    return Boolean(selection && !selection.isCollapsed);
}

/** How far (px) the pointer may move between press and release for a click that is not a drag. */
const DRAG_PX = 4;
/** How long (ms) a row click waits for a second click (a double click selects a word, it does not jump). */
const ROW_JUMP_DELAY = 250;

/** The last press in the transcript: where it started, whether text was selected then (its click clears
    that selection, it does not jump), and the row jump waiting for a possible second click. */
const press = { x: 0, y: 0, onSelection: false, timer: 0 };

function onPress(event) {
    press.x = event.clientX;
    press.y = event.clientY;
    press.onSelection = textSelected();
}

/* Whether this click ends a press that cannot jump: it started on a selection or dragged (over the words:
   transcript-select.js may turn the words into its own selection before the click). A click without a
   press (detail 0: a script, assistive technology) never counts as one. */
function pressedAway(event) {
    if (event.detail === 0) return false;
    const moved = Math.abs(event.clientX - press.x) > DRAG_PX || Math.abs(event.clientY - press.y) > DRAG_PX;
    return press.onSelection || moved;
}

/* A click that is not a plain jump to its row: see the module docstring. */
function notARowJump(event, box) {
    if (event.button !== 0 || event.detail > 1) return true;
    if (event.shiftKey || event.ctrlKey || event.metaKey || event.altKey) return true;
    if (box.classList.contains('sp-transcript-reviewing') || textSelected()) return true;
    return Boolean(event.target.closest(PASSAGE_CONTROLS));
}

/* A click on a passage row plays the recording from that passage, once no second click (a double click
   on a word) has come and no text is selected. */
function onRowClick(event, box) {
    window.clearTimeout(press.timer);
    const away = pressedAway(event);
    press.onSelection = false;
    if (away || notARowJump(event, box)) return;
    const item = event.target.closest('.sp-transcript-passage[data-seek]');
    const player = playerFor(box);
    if (!item || !box.contains(item) || !player) return;
    press.timer = window.setTimeout(() => {
        if (textSelected() || !item.isConnected || box.classList.contains('sp-transcript-reviewing')) return;
        window.history.replaceState(null, '', `#${item.id}`);
        // The row is where the reader clicked: it is marked and focused, not scrolled.
        markCurrent(item, { scroll: null });
        seekAndPlay(player, item.getAttribute('data-seek'));
    }, ROW_JUMP_DELAY);
}

async function search(box, form) {
    const input = form.querySelector('input[name="q"]');
    const q = input ? input.value.trim() : '';
    const clear = form.querySelector('[data-sp-transcript-clear]');
    const url = `${box.getAttribute('data-url')}?${new URLSearchParams(q ? { q } : { page: '1' })}`;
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
    const url = `${box.getAttribute('data-url')}?through=${number}`;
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
    watchMore(box);
    box.addEventListener('click', (event) => {
        const more = event.target.closest('[data-sp-transcript-more] button');
        if (more) {
            event.preventDefault();
            loadNextPage(box);
            return;
        }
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
        if (!onTimeClick(event, box)) onRowClick(event, box);
    });
    box.addEventListener('pointerdown', onPress);
    box.addEventListener('pointercancel', () => { press.onSelection = false; });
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
