import { resolveSchemaFields } from '../lib/metadata-fields';

// A list field shows this many values until "Show all" is pressed.
export const LIST_LIMIT = 10;
// The collapsed summary shows this many values of a list, then "+N more".
export const SUMMARY_LIMIT = 3;

export function issueMetadataPanel(initial) {
        var i18n = Object.assign({
            tagsPlaceholder: 'Type and press Enter...',
            addMore: 'Add more...',
            yes: 'Yes',
            no: 'No',
            countFields: '%(filled)s/%(total)s fields',
            saving: 'Saving...',
            saveMetadata: 'Save Metadata',
            saveFailed: 'The metadata could not be saved.',
            showAll: 'Show all (%(count)s)',
            showLess: 'Show less',
            moreValues: '+%(count)s more'
        }, initial.i18n || {});

        // {key: {id: name}}: the people and versions user and version fields hold, named
        // for this reader by the server; an id without a name is shown as stored.
        var valueNames = initial.names || {};
        var metadataObj = JSON.parse(JSON.stringify(initial.metadata || {}));
        var resolved = resolveSchemaFields(initial.schemas || [], metadataObj, i18n.tagsPlaceholder);

        return {
            i18n: i18n,
            expanded: false,
            dirty: false,
            saving: false,
            // The server's reason for refusing the last save; the panel stays editable.
            error: '',
            // {key: true} for the list fields showing every value.
            showAll: {},
            fields: resolved.fields,
            schemaNames: resolved.schemaNames,
            metadata: metadataObj,
            savedMetadata: JSON.parse(JSON.stringify(metadataObj)),
            issueRef: initial.issueRef || '',
            projectKey: initial.projectKey || '',
            lockVersion: initial.lockVersion || 0,

            get totalCount() { return this.fields.length; },
            get filledCount() {
                var count = 0;
                for (var i = 0; i < this.fields.length; i++) {
                    var v = this.metadata[this.fields[i].key];
                    if (Array.isArray(v)) { if (v.length > 0) count++; }
                    else if (typeof v === 'boolean') { count++; }
                    else if (v !== '' && v !== null && v !== undefined) { count++; }
                }
                return count;
            },
            get fieldsLabel() {
                return i18n.countFields
                    .replace('%(filled)s', this.filledCount)
                    .replace('%(total)s', this.totalCount);
            },

            valueText(key, value) {
                var names = valueNames[key] || {};
                var name = names[String(value)];
                return name !== undefined ? name : String(value);
            },

            /** True when the list in *key* is longer than the limit (it gets a Show all button). */
            isLong(key) {
                var v = this.metadata[key];
                return Array.isArray(v) && v.length > LIST_LIMIT;
            },

            /** True when the list in *key* is cut to the limit right now. */
            isTruncated(key) {
                return this.isLong(key) && !this.showAll[key];
            },

            /** The values of the list in *key* to show, each with its index in the full list. */
            visibleTags(key) {
                var v = this.metadata[key] || [];
                var shown = this.isTruncated(key) ? v.slice(0, LIST_LIMIT) : v;
                return shown.map(function (tag, i) { return { tag: tag, index: i }; });
            },

            toggleShowAll(key) {
                this.showAll[key] = !this.showAll[key];
            },

            showAllLabel(key) {
                if (this.showAll[key]) return i18n.showLess;
                return i18n.showAll.replace('%(count)s', (this.metadata[key] || []).length);
            },

            /** "+N more" in the summary opens the panel with the whole list on show. */
            expandField(key) {
                this.showAll[key] = true;
                this.expanded = true;
            },

            metadataSearchUrl(slug, value, isArray) {
                return spUrl('/search/?scope=issues&mf=' + encodeURIComponent(slug) +
                    '&mv=' + encodeURIComponent(value) + '&ma=' + (isArray ? '1' : '0'));
            },

            get summaryChips() {
                var chips = [];
                for (var i = 0; i < this.fields.length; i++) {
                    var f = this.fields[i];
                    var v = this.metadata[f.key];
                    if (v === '' || v === null || v === undefined) continue;
                    if (Array.isArray(v) && v.length === 0) continue;
                    var cls = '';
                    var values = [];
                    var more = 0;
                    if (Array.isArray(v)) {
                        // Each array element renders as its own clickable tag-link;
                        // a long list shows its first few and "+N more" ("+1 more"
                        // would take the room of the one value it hides).
                        cls = 'sp-ms-tag';
                        var n = v.length > SUMMARY_LIMIT + 1 ? SUMMARY_LIMIT : v.length;
                        more = v.length - n;
                        for (var j = 0; j < n; j++) {
                            values.push({ text: this.valueText(f.key, v[j]), href: this.metadataSearchUrl(f.key, v[j], true) });
                        }
                    } else if (typeof v === 'boolean') {
                        values.push({ text: v ? i18n.yes : i18n.no, href: null });
                    } else if (f.inputType === 'enum') {
                        cls = 'sp-ms-enum';
                        values.push({ text: String(v), href: this.metadataSearchUrl(f.key, v, false) });
                    } else {
                        values.push({ text: this.valueText(f.key, v), href: this.metadataSearchUrl(f.key, v, false) });
                    }
                    chips.push({
                        key: f.key, label: f.label, values: values, chipClass: cls, more: more,
                        moreLabel: more ? i18n.moreValues.replace('%(count)s', more) : ''
                    });
                }
                return chips;
            },

            addTag(key, event) {
                var val = event.target.value.trim();
                if (!val) return;
                if (!this.metadata[key]) this.metadata[key] = [];
                if (this.metadata[key].indexOf(val) === -1) this.metadata[key].push(val);
                // A new value goes to the end: show the whole list so it is seen.
                if (this.isLong(key)) this.showAll[key] = true;
                event.target.value = '';
                this.dirty = true;
            },

            removeLastTag(key, event) {
                if (event.target.value !== '') return;
                // Never remove a value the reader cannot see: the first Backspace
                // on a cut list shows the whole list instead.
                if (this.isTruncated(key)) {
                    this.showAll[key] = true;
                    return;
                }
                if (this.metadata[key] && this.metadata[key].length > 0) {
                    this.metadata[key].pop();
                    this.dirty = true;
                }
            },

            hasMultiValue(key, opt) {
                return (this.metadata[key] || []).indexOf(opt) !== -1;
            },

            toggleMulti(key, opt) {
                if (!this.metadata[key]) this.metadata[key] = [];
                var idx = this.metadata[key].indexOf(opt);
                if (idx >= 0) this.metadata[key].splice(idx, 1);
                else this.metadata[key].push(opt);
                this.dirty = true;
            },

            revert() {
                this.metadata = JSON.parse(JSON.stringify(this.savedMetadata));
                this.dirty = false;
                this.error = '';
            },

            async save() {
                this.saving = true;
                this.error = '';
                try {
                    // Build clean metadata (only filled values)
                    var clean = {};
                    for (var i = 0; i < this.fields.length; i++) {
                        var f = this.fields[i];
                        var v = this.metadata[f.key];
                        if (v === '' || v === null || v === undefined) continue;
                        if (Array.isArray(v) && v.length === 0) continue;
                        clean[f.key] = v;
                    }
                    var res = await spFetch('/api/v1/issues/' + this.issueRef + '/', {
                        method: 'PATCH',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ metadata: clean, lock_version: this.lockVersion })
                    });
                    if (res.ok) {
                        var data = await res.json();
                        if (data.lock_version) this.lockVersion = data.lock_version;
                        this.savedMetadata = JSON.parse(JSON.stringify(this.metadata));
                        this.dirty = false;
                    } else {
                        // A refused value (schema, workflow rule, stale version):
                        // show why, and keep the edits so they can be corrected.
                        var body = null;
                        try { body = await res.json(); } catch (_parse) { /* not JSON */ }
                        var first = body && body.errors && body.errors[0];
                        this.error = (first && first.message) || i18n.saveFailed;
                    }
                } catch (_e) {
                    this.error = i18n.saveFailed;
                }
                this.saving = false;
            }
        };
    }
