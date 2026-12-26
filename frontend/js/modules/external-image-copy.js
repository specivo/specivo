/* Images from other sites that Specivo copies (copy mode of the external images setting).

   Markdown rendering points such an image at Specivo's copy ([data-external-copy] holds the original
   URL, [data-external-copy-note] the translated "not copied" text). Until the worker has the copy,
   that address answers 404: the image is then swapped for the same placeholder the blocked mode
   renders on the server, a link to the original that opens in a new tab without a referrer (plain
   text inside a link, since links do not nest). Only an http(s) URL becomes a link. The next page
   load tries the copy again. Image errors do not bubble, so one capturing listener on the document
   covers images added later by htmx; images that failed before this code ran are handled at start. */

const SELECTOR = 'img[data-external-copy]';

function safeHref(url) {
    try {
        const parsed = new URL(url);
        return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.href : '';
    } catch {
        return '';
    }
}

/**
 * Replace *img* with the placeholder described above.
 * @param {HTMLImageElement} img
 */
export function showPlaceholder(img) {
    const doc = img.ownerDocument;
    const href = safeHref(img.getAttribute('data-external-copy') || '');
    const inLink = Boolean(img.parentElement && img.parentElement.closest('a'));
    const box = doc.createElement(href && !inLink ? 'a' : 'span');
    box.className = 'sp-external-image';
    box.setAttribute('data-testid', 'external-image-pending');
    const alt = (img.getAttribute('alt') || '').trim();
    if (alt) {
        const label = doc.createElement('span');
        label.className = 'sp-external-image-alt';
        label.textContent = alt;
        box.append(label, ' ');
    }
    const note = doc.createElement('span');
    note.className = 'sp-external-image-note';
    note.textContent = img.getAttribute('data-external-copy-note') || '';
    box.append(note);
    if (box.tagName === 'A') {
        box.setAttribute('href', href);
        box.setAttribute('target', '_blank');
        box.setAttribute('rel', 'noopener noreferrer nofollow');
    }
    img.replaceWith(box);
}

function failed(img) {
    return img.complete && img.naturalWidth === 0;
}

export function initExternalImageCopy(root = document) {
    root.addEventListener(
        'error',
        (event) => {
            const target = event.target;
            if (target instanceof HTMLImageElement && target.matches(SELECTOR)) showPlaceholder(target);
        },
        true,
    );
    root.querySelectorAll(SELECTOR).forEach((img) => {
        if (failed(img)) showPlaceholder(img);
    });
}
