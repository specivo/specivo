/* Recording players (Transcript tab and speakers page): load the recording again when it fails.

   A stream request refused because the reader has too many recordings open (429
   media_streams_busy, Retry-After: 5) shows on the media element only as an `error`: its status
   cannot be read there. So on a network or source error the player waits RETRY_DELAY_MS and loads
   the same source again, keeping its time (and playing on if it was playing), at most RETRY_TRIES
   times in a row; a load that gets as far as the metadata starts the count again. The note under
   the player ([data-sp-player-retry], a polite live region) says it is trying again, and after the
   last try that too many recordings are open elsewhere, and a "Try again" button
   ([data-sp-player-reload]) appears that starts the same tries over (a failed media element does not
   load again when played). The texts come translated in the note's data-msg-retrying and
   data-msg-busy attributes. An aborted load (the page left it) and a decoding error (the file
   itself) are not retried. A load that failed before this code ran (the element loads while the page
   is parsed) is handled as if it had just failed. */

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
 * Load *media* again after a failed load, as described above; the note and the button are looked up
 * in *box*, the player's container (either may be missing).
 * @param {HTMLMediaElement} media
 * @param {HTMLElement|null} box
 * @param {{delay?: number, tries?: number}} [options]
 */
export function keepLoading(media, box, { delay = RETRY_DELAY_MS, tries = RETRY_TRIES } = {}) {
    const note = box && box.querySelector('[data-sp-player-retry]');
    const again = box && box.querySelector('[data-sp-player-reload]');
    let left = tries;
    let waiting = false;
    let resume = null;
    const showAgain = (on) => { if (again) again.hidden = !on; };
    if (again) {
        again.addEventListener('click', () => {
            left = tries;
            showAgain(false);
            say(note, null);
            media.load();
        });
    }
    const onError = () => {
        if (waiting || !retriable(media.error)) return;
        if (left <= 0) {
            say(note, 'busy');
            showAgain(true);
            return;
        }
        left -= 1;
        waiting = true;
        // A load that failed again has reset the time: keep the one from before the first failure.
        if (!resume) resume = { time: media.currentTime || 0, play: !media.paused };
        say(note, 'retrying');
        window.setTimeout(() => {
            waiting = false;
            if (media.isConnected) media.load();
        }, delay);
    };
    media.addEventListener('error', onError);
    media.addEventListener('loadedmetadata', () => {
        left = tries;
        say(note, null);
        showAgain(false);
        if (!resume) return;
        const { time, play } = resume;
        resume = null;
        if (time) media.currentTime = time;
        if (play) {
            const started = media.play();
            if (started && started.catch) started.catch(() => {});
        }
    });
    // The element starts loading while the page is parsed: its first answer may have failed already.
    if (media.error) onError();
}
