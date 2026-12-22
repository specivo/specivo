/* Recording players (Transcript tab and speakers page): load the recording again when it fails.

   A stream request refused because the reader has too many recordings open (429
   media_streams_busy, Retry-After: 5) shows on the media element only as an `error`: its status
   cannot be read there. So on a network or source error the player waits RETRY_DELAY_MS and loads
   the same source again, keeping its time (and playing on if it was playing), at most RETRY_TRIES
   times in a row; a load that gets as far as the metadata starts the count again. The note under
   the player ([data-sp-player-retry], a polite live region) says it is trying again, and after the
   last try that too many recordings are open elsewhere. Its texts come translated in the note's
   data-msg-retrying and data-msg-busy attributes. An aborted load (the page left it) and a
   decoding error (the file itself) are not retried. */

export const RETRY_DELAY_MS = 5000;
export const RETRY_TRIES = 3;

const MEDIA_ERR_NETWORK = 2;
const MEDIA_ERR_SRC_NOT_SUPPORTED = 4;

function retriable(error) {
    return Boolean(error) && (error.code === MEDIA_ERR_NETWORK || error.code === MEDIA_ERR_SRC_NOT_SUPPORTED);
}

function say(note, key) {
    if (!note) return;
    note.textContent = key ? note.getAttribute(`data-msg-${key}`) || '' : '';
}

/**
 * Load *media* again after a failed load, as described above; *note* shows what happens (may be null).
 * @param {HTMLMediaElement} media
 * @param {HTMLElement|null} note
 * @param {{delay?: number, tries?: number}} [options]
 */
export function keepLoading(media, note, { delay = RETRY_DELAY_MS, tries = RETRY_TRIES } = {}) {
    let left = tries;
    let waiting = false;
    let resume = null;
    media.addEventListener('error', () => {
        if (waiting || !retriable(media.error)) return;
        if (left <= 0) {
            say(note, 'busy');
            return;
        }
        left -= 1;
        waiting = true;
        // A load that failed again has reset the time: keep the one from before the first failure.
        if (!resume) resume = { time: media.currentTime || 0, play: !media.paused };
        say(note, 'retrying');
        window.setTimeout(() => {
            waiting = false;
            media.load();
        }, delay);
    });
    media.addEventListener('loadedmetadata', () => {
        left = tries;
        say(note, null);
        if (!resume) return;
        const { time, play } = resume;
        resume = null;
        if (time) media.currentTime = time;
        if (play) {
            const started = media.play();
            if (started && started.catch) started.catch(() => {});
        }
    });
}
