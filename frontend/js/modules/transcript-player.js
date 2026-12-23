/* Meeting page, Transcript tab: the player bar around the native audio or video element, and follow mode.

   The bar (pages/meetings/_transcript.html, [data-sp-player-bar]) plays or pauses, goes back 5 s,
   sets the speed (0.75 to 2x) and shows the current time; the native controls stay for seeking.
   Follow mode: on every `timeupdate` the passage being played (a binary search over the loaded
   passages' start times, transcript-review-rules.js) becomes the current one (.sp-transcript-current,
   aria-current) without taking the focus; with "Follow" pressed it is also scrolled into view, unless
   a passage is being edited. Passages loaded later (more pages, review edits) are picked up through a
   MutationObserver on the list. When the time is past the start of the last loaded passage and more
   remain, the next page is loaded first (transcript.js's loadNextPage), then the passage is marked; a
   seek far ahead loads pages until the time is covered, at most FOLLOW_PAGES pages per seek (past that,
   or when a page fails to load, nothing is marked or loaded until the next seek). Pages load with
   "Follow" off too (it only decides the scrolling), and in search results the next page of matches
   loads. Nothing is announced and the focus stays where it is. Clicking a passage time or row to seek
   is transcript.js's. A recording that fails to load is loaded again a few times (media-retry.js).

   The passage follow mode marks also carries .sp-transcript-now, the playback position: it stays there
   when the reader moves the current passage elsewhere (Up, Down, a link). The CSS tells the passages
   before it (played), it, and the ones after it (upcoming) apart with that one class, and only while a
   list item has it; the key under the player explains the marks (shown here: without JavaScript nothing
   marks the passages or jumps). */

import { keepLoading } from './media-retry';
import { hasNextPage, loadNextPage, markCurrent } from './transcript';
import { clockText, needsNextPage, passageAt, timedPassages } from './transcript-review-rules';

/** The most pages follow mode loads for one seek before it gives up until the next seek. */
const FOLLOW_PAGES = 10;

/** The passage at the playback position (played before it, upcoming after it). */
const NOW = 'sp-transcript-now';

/**
 * @typedef {object} Player
 * @property {HTMLMediaElement} media
 * @property {() => void} togglePlay
 * @property {() => boolean} playing
 */

function seconds(value) {
    if (value === null || value === undefined || value === '') return null;
    const number = Number(value);
    return Number.isFinite(number) ? number : null;
}

/** The loaded passages with their times in seconds of the recording, in reading order. */
function entriesOf(list) {
    return Array.from(list.querySelectorAll('.sp-transcript-passage[data-passage]')).map((item) => ({
        number: Number(item.getAttribute('data-passage')),
        start: seconds(item.getAttribute('data-seek')),
        end: seconds(item.getAttribute('data-seek-end')),
    }));
}

function bindBar(bar, media) {
    const play = bar.querySelector('[data-sp-player-play]');
    const back = bar.querySelector('[data-sp-player-back]');
    const speed = bar.querySelector('[data-sp-player-speed]');
    const now = bar.querySelector('[data-sp-player-now]');
    const showState = () => {
        const on = !media.paused && !media.ended;
        bar.classList.toggle('sp-player-playing', on);
        if (play) play.setAttribute('aria-label', bar.getAttribute(on ? 'data-label-pause' : 'data-label-play') || '');
    };
    const toggle = () => {
        if (media.paused || media.ended) {
            const started = media.play();
            if (started && started.catch) started.catch(() => {});
        } else {
            media.pause();
        }
    };
    if (play) play.addEventListener('click', toggle);
    if (back) back.addEventListener('click', () => { media.currentTime = Math.max(0, (media.currentTime || 0) - 5); });
    if (speed) {
        speed.addEventListener('change', () => { media.playbackRate = Number(speed.value) || 1; });
        // The element resets its rate when a new source loads.
        media.addEventListener('loadedmetadata', () => { media.playbackRate = Number(speed.value) || 1; });
    }
    media.addEventListener('play', showState);
    media.addEventListener('pause', showState);
    media.addEventListener('ended', showState);
    media.addEventListener('timeupdate', () => { if (now) now.textContent = clockText(media.currentTime); });
    showState();
    return toggle;
}

/**
 * Follow mode over the transcript list *list* for *media*; *editing* says whether a passage is being edited.
 * @param {HTMLMediaElement} media
 * @param {HTMLElement} list
 * @param {HTMLElement|null} followButton the "Follow" toggle (aria-pressed)
 * @param {() => boolean} editing
 */
function bindFollow(media, list, followButton, editing) {
    const box = list.closest('[data-sp-transcript]');
    let timed = null;
    let followed = null;
    /** Pages are being loaded for the current time; `stalled`: the last seek used up FOLLOW_PAGES or a
        page failed to load, so nothing more is asked before the next seek. */
    let covering = false;
    let stalled = false;
    if (followButton) {
        followButton.addEventListener('click', () => {
            const on = followButton.getAttribute('aria-pressed') !== 'true';
            followButton.setAttribute('aria-pressed', on ? 'true' : 'false');
        });
    }
    const loaded = () => {
        if (timed === null) timed = timedPassages(entriesOf(list));
        return timed;
    };
    const unmark = () => {
        if (followed && followed.isConnected) {
            followed.classList.remove('sp-transcript-current', NOW);
            followed.removeAttribute('aria-current');
        }
        followed = null;
    };
    const show = () => {
        const all = loaded();
        if (hasNextPage(box) && needsNextPage(all, media.currentTime)) {
            // The passage being played is on a page not loaded (yet, or past the seek's budget).
            unmark();
            return;
        }
        const index = passageAt(all, media.currentTime);
        const item = index >= 0 ? document.getElementById(`p${all[index].number}`) : null;
        if (item === followed) return;
        const follow = !followButton || followButton.getAttribute('aria-pressed') === 'true';
        if (item) {
            markCurrent(item, { focus: false, scroll: follow && !editing() ? 'nearest' : null });
            if (followed && followed.isConnected) followed.classList.remove(NOW);
            item.classList.add(NOW);
            followed = item;
        } else {
            unmark();
        }
    };
    /* A redraw (a review edit, a merge, a link) replaced the passage at the playback position: put the
       position back on the passage now there, also while paused. It becomes the current passage again only
       if the replaced one was (aria-current stays where the reader put it), and nothing scrolls. */
    const keepPosition = () => {
        const wasCurrent = followed.classList.contains('sp-transcript-current');
        followed = null;
        const all = loaded();
        if (covering || (hasNextPage(box) && needsNextPage(all, media.currentTime))) return;
        const index = passageAt(all, media.currentTime);
        const item = index >= 0 ? document.getElementById(`p${all[index].number}`) : null;
        if (!item) return;
        if (wasCurrent) markCurrent(item, { focus: false, scroll: null });
        item.classList.add(NOW);
        followed = item;
    };
    new MutationObserver(() => {
        timed = null;
        if (followed && !followed.isConnected) keepPosition();
    }).observe(list, { childList: true });
    /* Load pages until the time is covered (FOLLOW_PAGES at most per seek), then mark the passage. */
    let seeks = 0;
    const cover = async () => {
        covering = true;
        let seen = seeks;
        let pages = 0;
        try {
            while (hasNextPage(box) && needsNextPage(loaded(), media.currentTime)) {
                // A seek while pages load starts the budget again.
                if (seeks !== seen) {
                    seen = seeks;
                    pages = 0;
                }
                // Past the budget, or a page that did not load: wait for the next seek, not the next timeupdate.
                if (pages === FOLLOW_PAGES || !await loadNextPage(box)) {
                    stalled = seeks === seen;
                    break;
                }
                pages += 1;
            }
        } finally {
            covering = false;
        }
        show();
    };
    media.addEventListener('seeking', () => {
        seeks += 1;
        stalled = false;
    });
    media.addEventListener('timeupdate', () => {
        if (covering) return;
        if (!stalled && hasNextPage(box) && needsNextPage(loaded(), media.currentTime)) {
            cover();
            return;
        }
        show();
    });
}

/**
 * Wire the player bar and follow mode of the Transcript tab, if the page has a player.
 * @param {() => boolean} editing whether review mode has a passage open in the editor
 * @returns {Player|null}
 */
export function initTranscriptPlayer(editing = () => false) {
    const media = document.querySelector('[data-sp-transcript-player]');
    if (!media) return null;
    const box = media.closest('.sp-transcript-player');
    keepLoading(media, box);
    if (box && window.ResizeObserver) {
        // Passages and focused controls scroll clear of the sticky player (scroll-margin-top in the CSS).
        new ResizeObserver(() => {
            document.documentElement.style.setProperty('--sp-player-h', `${box.offsetHeight}px`);
        }).observe(box);
    }
    const bar = document.querySelector('[data-sp-player-bar]');
    const toggle = bar ? bindBar(bar, media) : () => {};
    const key = document.querySelector('[data-sp-player-key]');
    if (key) key.hidden = false;
    const list = document.querySelector('[data-sp-transcript] .sp-transcript-list');
    if (list) bindFollow(media, list, bar && bar.querySelector('[data-sp-player-follow]'), editing);
    return { media, togglePlay: toggle, playing: () => !media.paused && !media.ended };
}
