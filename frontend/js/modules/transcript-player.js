/* Meeting page, Transcript tab: the player bar around the native audio or video element, and follow mode.

   The bar (pages/meetings/_transcript.html, [data-sp-player-bar]) plays or pauses, goes back 5 s,
   sets the speed (0.75 to 2x) and shows the current time; the native controls stay for seeking.
   Follow mode: on every `timeupdate` the passage being played (a binary search over the loaded
   passages' start times, transcript-review-rules.js) becomes the current one (.sp-transcript-current,
   aria-current) without taking the focus; with "Follow" pressed it is also scrolled into view, unless
   a passage is being edited. Passages loaded later (more pages, review edits) are picked up through a
   MutationObserver on the list. Clicking a passage time to seek is transcript.js's. A recording that
   fails to load is loaded again a few times (media-retry.js). */

import { keepLoading } from './media-retry';
import { markCurrent } from './transcript';
import { clockText, passageAt, timedPassages } from './transcript-review-rules';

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
    let timed = null;
    let followed = null;
    new MutationObserver(() => { timed = null; }).observe(list, { childList: true });
    if (followButton) {
        followButton.addEventListener('click', () => {
            const on = followButton.getAttribute('aria-pressed') !== 'true';
            followButton.setAttribute('aria-pressed', on ? 'true' : 'false');
        });
    }
    media.addEventListener('timeupdate', () => {
        if (timed === null) timed = timedPassages(entriesOf(list));
        const index = passageAt(timed, media.currentTime);
        const item = index >= 0 ? document.getElementById(`p${timed[index].number}`) : null;
        if (item === followed) return;
        const follow = !followButton || followButton.getAttribute('aria-pressed') === 'true';
        if (item) {
            markCurrent(item, { focus: false, scroll: follow && !editing() ? 'nearest' : null });
        } else if (followed && followed.isConnected) {
            followed.classList.remove('sp-transcript-current');
            followed.removeAttribute('aria-current');
        }
        followed = item;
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
    keepLoading(media, box && box.querySelector('[data-sp-player-retry]'));
    if (box && window.ResizeObserver) {
        // Passages and focused controls scroll clear of the sticky player (scroll-margin-top in the CSS).
        new ResizeObserver(() => {
            document.documentElement.style.setProperty('--sp-player-h', `${box.offsetHeight}px`);
        }).observe(box);
    }
    const bar = document.querySelector('[data-sp-player-bar]');
    const toggle = bar ? bindBar(bar, media) : () => {};
    const list = document.querySelector('[data-sp-transcript] .sp-transcript-list');
    if (list) bindFollow(media, list, bar && bar.querySelector('[data-sp-player-follow]'), editing);
    return { media, togglePlay: toggle, playing: () => !media.paused && !media.ended };
}
