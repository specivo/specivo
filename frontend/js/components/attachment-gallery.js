/* The image lightbox behind the file tiles under comments
   (components/attachments.html: attachment_tiles, attachment_lightbox).
   Tiles are rendered on the server; an image tile carries its file's URL,
   name and size in data-url / data-name / data-size. */

export function lightboxMethods() {
    return {
        lightbox: null,

        openLightboxFrom(el) {
            this.lightbox = {
                url: el.dataset.url,
                name: el.dataset.name || '',
                size: el.dataset.size || ''
            };
        },

        /* A thumbnail the server could not make: show the file badge instead. */
        thumbFailed(event) {
            var tile = event.target.closest('.sp-att-tile');
            if (tile) tile.classList.add('sp-att-tile-nothumb');
        }
    };
}

export function attachmentGallery() {
    return lightboxMethods();
}
