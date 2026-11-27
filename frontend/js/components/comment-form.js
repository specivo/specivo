/* The comment composer: a new comment under the activity, or an existing one
   being edited. Files come from the paperclip, drag and drop onto the
   composer, or an image pasted into the text. They are checked here against
   the server's limits (size, type, count), shown as tiles, and sent with the
   comment in one multipart request, so the comment and its files are saved
   together or not at all. */
import { lightboxMethods } from './attachment-gallery';

var EXT_ICON = {
    pdf: 'pdf', doc: 'doc', docx: 'doc',
    xls: 'xls', xlsx: 'xls', csv: 'xls',
    zip: 'zip', gz: 'zip', tar: 'zip', '7z': 'zip', rar: 'zip',
    txt: 'txt', md: 'txt', json: 'txt', yml: 'txt', yaml: 'txt'
};
var PREVIEW_TYPES = ['image/png', 'image/jpeg', 'image/gif', 'image/webp'];
/* Larger images are previewed with their badge, not decoded in the page. */
var PREVIEW_MAX_BYTES = 10 * 1024 * 1024;

function extOf(name) {
    var parts = (name || '').split('.');
    return parts.length > 1 ? parts[parts.length - 1].toLowerCase() : '';
}

function sizeLabel(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

/* A pasted image has a generic name ("image.png"); give it a dated one so
   several pastes do not collide. */
function pastedName(file) {
    var ext = (file.type || 'image/png').split('/')[1] || 'png';
    if (ext === 'jpeg') ext = 'jpg';
    var d = new Date();
    function pad(n) { return (n < 10 ? '0' : '') + n; }
    return 'pasted-' + d.getFullYear() + pad(d.getMonth() + 1) + pad(d.getDate()) + '-' +
        pad(d.getHours()) + pad(d.getMinutes()) + pad(d.getSeconds()) + '.' + ext;
}

export function commentForm(initial) {
    var seq = 0;
    var component = {
        displayKey: initial.displayKey || '',
        mode: initial.mode || 'create',
        journalId: initial.journalId || null,
        initialNotes: initial.notes || '',
        notes: initial.notes || '',
        maxBytes: initial.maxBytes || 0,
        maxFiles: initial.maxFiles || 20,
        existingCount: initial.existingCount || 0,
        allowedTypes: initial.allowedTypes || [],
        canAttach: initial.canAttach !== false,
        pending: [],
        removeIds: [],
        dragging: false,
        submitting: false,
        loading: false,
        progress: 0,
        error: '',
        msgTooLarge: 'Too large',
        msgBlockedType: 'This file type is not allowed',
        msgTooMany: 'Too many files',
        msgEmpty: 'Write a comment or attach a file.',
        msgFailed: 'Saving the comment failed.',
        msgConnectFailed: 'Unable to connect.',
        msgFileLabel: 'FILE',
        msgRemove: 'Remove this file',
        msgKeep: 'Keep this file',

        init() {
            var d = this.$el.dataset;
            ['TooLarge', 'BlockedType', 'TooMany', 'Empty', 'Failed', 'ConnectFailed', 'FileLabel', 'Remove', 'Keep']
                .forEach(function (k) {
                    var v = d['msg' + k];
                    if (v) this['msg' + k] = v;
                }, this);
            if (this.mode === 'edit' && this.journalId) this._loadNotes();
        },

        /* The comment's text as written, for the editor. */
        async _loadNotes() {
            this.loading = true;
            try {
                var res = await spFetch('/api/v1/issues/' + encodeURIComponent(this.displayKey) +
                    '/journals/' + this.journalId + '/');
                if (res.ok) {
                    var data = await res.json();
                    this.initialNotes = data.notes || '';
                    this.notes = this.initialNotes;
                } else {
                    this.error = this.msgFailed;
                }
            } catch (_e) {
                this.error = this.msgConnectFailed;
            }
            this.loading = false;
        },

        get keptCount() {
            return this.existingCount - this.removeIds.length;
        },

        get hasUploads() {
            return this.pending.length > 0;
        },

        get hasErrors() {
            return this.pending.some(function (p) { return !!p.error; });
        },

        get changed() {
            return this.notes !== this.initialNotes || this.pending.length > 0 || this.removeIds.length > 0;
        },

        get canSubmit() {
            if (this.submitting || this.loading || this.hasErrors) return false;
            if (this.pending.length + this.keptCount > this.maxFiles) return false;
            var hasContent = this.notes.trim() !== '' || this.pending.length > 0 || this.keptCount > 0;
            if (!hasContent) return false;
            return this.mode === 'create' || this.changed;
        },

        isRemoved(id) {
            return this.removeIds.indexOf(id) !== -1;
        },

        toggleRemove(id) {
            var i = this.removeIds.indexOf(id);
            if (i === -1) this.removeIds.push(id); else this.removeIds.splice(i, 1);
        },

        onFileInput(event) {
            this.addFiles(event.target.files);
            event.target.value = '';
        },

        onDrop(event) {
            this.dragging = false;
            if (!this.canAttach) return;
            var dt = event.dataTransfer;
            if (dt && dt.files && dt.files.length) this.addFiles(dt.files);
        },

        /* Only files are taken from the clipboard; pasted text goes into the
           textarea as usual. */
        onPaste(event) {
            if (!this.canAttach) return;
            var items = event.clipboardData && event.clipboardData.items;
            if (!items) return;
            var files = [];
            for (var i = 0; i < items.length; i++) {
                if (items[i].kind !== 'file') continue;
                var f = items[i].getAsFile();
                if (!f) continue;
                if (!f.name || f.name === 'image.png') {
                    f = new File([f], pastedName(f), { type: f.type });
                }
                files.push(f);
            }
            if (files.length) {
                event.preventDefault();
                this.addFiles(files);
            }
        },

        addFiles(fileList) {
            this.error = '';
            for (var i = 0; i < fileList.length; i++) {
                this._addFile(fileList[i]);
            }
            if (this.pending.length + this.keptCount > this.maxFiles) {
                this.error = this.msgTooMany;
            }
        },

        _addFile(file) {
            var ext = extOf(file.name);
            var entry = {
                key: 'f' + (++seq),
                file: file,
                name: file.name,
                sizeLabel: sizeLabel(file.size),
                extLabel: ext ? ext.toUpperCase().substring(0, 4) : this.msgFileLabel,
                iconClass: EXT_ICON[ext] || 'generic',
                preview: '',
                error: ''
            };
            if (this.maxBytes && file.size > this.maxBytes) {
                entry.error = this.msgTooLarge;
            } else if (file.type && this.allowedTypes.length && this.allowedTypes.indexOf(file.type) === -1) {
                /* An empty type is sent as application/octet-stream, which is allowed. */
                entry.error = this.msgBlockedType;
            }
            this.pending.push(entry);
            if (!entry.error && PREVIEW_TYPES.indexOf(file.type) !== -1 && file.size <= PREVIEW_MAX_BYTES) {
                /* A data: URL, which the page's CSP allows for images (blob: is not). */
                var self = this;
                var reader = new FileReader();
                reader.onload = function () {
                    var p = self.pending.find(function (x) { return x.key === entry.key; });
                    if (p) p.preview = reader.result;
                };
                reader.readAsDataURL(file);
            }
        },

        removePending(key) {
            this.pending = this.pending.filter(function (p) { return p.key !== key; });
            if (this.pending.length + this.keptCount <= this.maxFiles && this.error === this.msgTooMany) {
                this.error = '';
            }
        },

        reset() {
            this.notes = this.initialNotes;
            this.pending = [];
            this.removeIds = [];
            this.error = '';
            this.progress = 0;
        },

        _formData() {
            var fd = new FormData();
            if (this.mode === 'create' || this.notes !== this.initialNotes) {
                fd.append('notes', this.notes);
            }
            this.pending.forEach(function (p) { fd.append('files', p.file, p.name); });
            this.removeIds.forEach(function (id) { fd.append('remove_attachment_ids', String(id)); });
            return fd;
        },

        _url() {
            var key = encodeURIComponent(this.displayKey);
            if (this.mode === 'create') return spUrl('/api/v1/issues/' + key + '/journals/with-files/');
            return spUrl('/api/v1/issues/' + key + '/journals/' + this.journalId + '/');
        },

        /* XMLHttpRequest rather than fetch(): it reports upload progress. */
        submit() {
            if (!this.canSubmit) {
                if (!this.submitting && !this.hasErrors) this.error = this.msgEmpty;
                return;
            }
            this.submitting = true;
            this.error = '';
            this.progress = 0;
            var self = this;
            var xhr = new XMLHttpRequest();
            xhr.open(this.mode === 'create' ? 'POST' : 'PATCH', this._url());
            xhr.setRequestHeader('X-CSRF-Token', _getCsrfToken());
            xhr.setRequestHeader('Accept', 'application/json');
            xhr.upload.onprogress = function (e) {
                if (e.lengthComputable) self.progress = Math.round((e.loaded / e.total) * 100);
            };
            xhr.onload = function () {
                if (xhr.status >= 200 && xhr.status < 300) {
                    self.progress = 100;
                    window.location.reload();
                    return;
                }
                var data = {};
                try { data = JSON.parse(xhr.responseText); } catch (_e) { /* not JSON */ }
                self.error = (data.errors && data.errors[0] && data.errors[0].message) || data.message || self.msgFailed;
                self.submitting = false;
            };
            xhr.onerror = function () {
                self.error = self.msgConnectFailed;
                self.submitting = false;
            };
            xhr.send(this._formData());
        }
    };
    /* The lightbox of the file tiles shown while editing (no getters there,
       so copying the properties is safe; Object.assign would flatten ours). */
    var lightbox = lightboxMethods();
    Object.keys(lightbox).forEach(function (k) { component[k] = lightbox[k]; });
    return component;
}
