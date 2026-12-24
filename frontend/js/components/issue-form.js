import {keepPageNotice} from '../lib/page-notice';
import {dateChange, requestReschedule, savedNotice} from '../lib/reschedule';

/* Scripts written without spaces between words (Han, Hiragana, Katakana,
   Thai, Lao, Myanmar, Khmer): a few characters already make a title. */
var UNSEGMENTED_SCRIPT = /[\u0E00-\u0EFF\u1000-\u109F\u1780-\u17FF\u19E0-\u19FF\u3040-\u30FF\u31F0-\u31FF\u3400-\u4DBF\u4E00-\u9FFF\uA9E0-\uA9FF\uAA60-\uAA7F\uF900-\uFAFF\uFF66-\uFF9F\u{20000}-\u{3134F}]/u;
var SIMILAR_DEBOUNCE_MS = 1000;
var SIMILAR_MIN_LENGTH = 10;
var SIMILAR_MIN_LENGTH_UNSEGMENTED = 4;
var SIMILAR_MAX_QUERY = 255;

/* Whole hours and minutes of a stored hours value ("1.75" -> 1 and 45); '' when unset. */
function hoursPart(value) {
    return (value === null || value === undefined || value === '') ? '' : Math.floor(parseFloat(value));
}
function minutesPart(value) {
    return (value === null || value === undefined || value === '') ? '' : Math.round((parseFloat(value) % 1) * 60);
}

/* Hours from the hour and minute inputs, rounded to 0.01; null when both are blank. */
function toHours(hours, minutes) {
    if ((hours === '' || hours === null) && (minutes === '' || minutes === null)) {
        return null;
    }
    return Math.round(((parseInt(hours) || 0) + Math.min(parseInt(minutes) || 0, 59) / 60) * 100) / 100;
}

/* The form's field values from *initial*, each with its default. */
function formFields(initial) {
    return {
        subject: initial.subject || '',
        tracker_id: initial.tracker_id || 0,
        description: initial.description || '',
        status_id: initial.status_id || 0,
        priority_id: initial.priority_id || 0,
        assigned_to_id: initial.assigned_to_id || null,
        start_date: initial.start_date || '',
        due_date: initial.due_date || '',
        done_ratio: initial.done_ratio || 0,
        version_id: initial.version_id || ''
    };
}

/* What the form is for (create or edit which issue) and what the reader may set, from *initial*. */
function formContext(initial) {
    return {
        is_private: initial.is_private || false,
        canSetPrivate: initial.canSetPrivate || false,
        trackerPrivateDefaults: initial.trackerPrivateDefaults || {},
        mode: initial.mode || 'create',
        projectKey: initial.projectKey || '',
        parentKey: initial.parentKey || '',
        parentErrorText: initial.parentErrorText || '',
        parentLookupFailedText: initial.parentLookupFailedText,
        parentError: '',
        displayKey: initial.displayKey || '',
        lockVersion: initial.lockVersion || 0,
        pendingTags: initial.tags || [],
        similarEnabled: initial.similarEnabled === true,
        canManageRelations: initial.canManageRelations === true,
        savedStart: initial.start_date || '',
        savedDue: initial.due_date || '',
        staleText: initial.staleText || '',
        staleNotice: '',
        saveError: '',
        // Confirmation for the issue page after a cascade was applied. Only then: without a cascade
        // the dates are saved with the other fields, as any edit, and the page shows them.
        _datesNotice: '',
        saveFailedText: initial.saveFailedText || ''
    };
}

/* The hour and minute inputs of the three estimates from *initial*. */
function estimateFields(initial) {
    return {
        est_hours: initial.estimated_hours ? Math.floor(parseFloat(initial.estimated_hours)) : '',
        est_minutes: initial.estimated_hours ? Math.round((parseFloat(initial.estimated_hours) % 1) * 60) : '',
        orig_hours: hoursPart(initial.original_estimate),
        orig_minutes: minutesPart(initial.original_estimate),
        rem_hours: hoursPart(initial.remaining_estimate),
        rem_minutes: minutesPart(initial.remaining_estimate)
    };
}

/* The estimated hours from the hour and minute inputs, rounded to 0.01; null when both are empty or zero. */
function estimatedHours(hours, minutes) {
    if (!hours && !minutes) return null;
    return Math.round(((parseInt(hours) || 0) + (parseInt(minutes) || 0) / 60) * 100) / 100;
}

/* The edit's date change for the reschedule preview, or null when no date changed, or
   when one was cleared (that moves no one: the edit saves both dates as before). */
export function editDateChange(form) {
    var startChanged = form.start_date !== form.savedStart;
    var dueChanged = form.due_date !== form.savedDue;
    if ((startChanged && !form.start_date) || (dueChanged && !form.due_date)) return null;
    if (!startChanged && !dueChanged) return null;
    return dateChange(form.displayKey, startChanged ? form.start_date : '', dueChanged ? form.due_date : '');
}

/* The issue's current lock version on the server, or null when it cannot be read. */
async function serverLockVersion(displayKey) {
    try {
        var res = await spFetch('/api/v1/issues/' + displayKey + '/');
        return res.ok ? (await res.json()).lock_version : null;
    } catch (_e) {
        return null;
    }
}

/* Send *body* as JSON to *url*; a failure is ignored (best-effort follow-up requests). */
async function sendBestEffort(url, method, body) {
    try {
        await spFetch(url, {
            method: method,
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body)
        });
    } catch (_e) { /* best-effort */ }
}

export function issueForm(initial) {
        return {
            submitting: false,
            ...formFields(initial),
            ...formContext(initial),
            ...estimateFields(initial),
            files: [],
            dragover: false,
            pendingRelations: [],
            showRelationForm: false,
            newRelationType: 'relates',
            newRelationKey: '',
            similarIssues: [],
            _similarTimer: null,
            _similarController: null,
            _similarLastSent: null,

            get canSubmit() {
                return !this.submitting && this.subject.trim() !== '';
            },

            // A new issue starts with the chosen tracker's private-by-default
            // setting; editing an issue never changes its privacy behind the user's back.
            applyTrackerPrivacyDefault() {
                if (this.mode !== 'create') return;
                this.is_private = this.trackerPrivateDefaults[String(this.tracker_id)] === true;
            },

            fileSizeKB(f) {
                return (f.size / 1024).toFixed(1) + ' KB';
            },

            init() {
                var self = this;
                this.$el.addEventListener('relation-issue-selected', function (e) {
                    self.newRelationKey = e.detail.key;
                });
                if (this.mode === 'create' && this.similarEnabled) {
                    this.$watch('subject', function () { self._subjectChanged(); });
                }
            },

            destroy() {
                clearTimeout(this._similarTimer);
                if (this._similarController) this._similarController.abort();
            },

            /* Similar issues: ask once the subject has rested for a second.
               Nothing here may get in the way of filing the issue: a failure
               only empties the list. */
            _similarQuery() {
                return this.subject.trim().slice(0, SIMILAR_MAX_QUERY);
            },

            _longEnough(q) {
                var min = UNSEGMENTED_SCRIPT.test(q) ? SIMILAR_MIN_LENGTH_UNSEGMENTED : SIMILAR_MIN_LENGTH;
                return Array.from(q).length >= min;
            },

            _subjectChanged() {
                var self = this;
                clearTimeout(this._similarTimer);
                if (!this._longEnough(this._similarQuery())) {
                    this._clearSimilar();
                    return;
                }
                this._similarTimer = setTimeout(function () { self._fetchSimilar(); }, SIMILAR_DEBOUNCE_MS);
            },

            _clearSimilar() {
                if (this._similarController) this._similarController.abort();
                this._similarController = null;
                this._similarLastSent = null;
                this.similarIssues = [];
            },

            async _fetchSimilar() {
                var q = this._similarQuery();
                if (!this._longEnough(q) || q === this._similarLastSent) return;
                if (this._similarController) this._similarController.abort();
                var controller = new AbortController();
                this._similarController = controller;
                this._similarLastSent = q;
                try {
                    var res = await spFetch(
                        '/api/v1/projects/' + encodeURIComponent(this.projectKey) +
                        '/issues/similar/?q=' + encodeURIComponent(q),
                        {signal: controller.signal}
                    );
                    if (!res.ok) throw new Error('similar issues: ' + res.status);
                    var data = await res.json();
                    if (controller !== this._similarController) return;
                    this.similarIssues = Array.isArray(data) ? data : [];
                } catch (_e) {
                    /* A newer request replaced this one: it owns the list. */
                    if (controller !== this._similarController) return;
                    this.similarIssues = [];
                    this._similarLastSent = null;
                } finally {
                    if (controller === this._similarController) this._similarController = null;
                }
            },

            markDuplicate(item) {
                var already = this.pendingRelations.some(function (r) {
                    return r.issue_key === item.key && r.relation_type === 'duplicates';
                });
                if (already) return;
                this.pendingRelations.push({
                    issue_key: item.key,
                    relation_type: 'duplicates',
                    type_label: this._relationLabel('duplicates')
                });
            },

            _relationLabel(type) {
                // Labels are translated in the template (i18n.relationTypes);
                // the English defaults only cover a caller that omits them.
                var typeLabels = Object.assign({
                    relates: 'Relates to',
                    blocks: 'Blocks',
                    blocked: 'Blocked by',
                    duplicates: 'Duplicates',
                    duplicated: 'Duplicated by',
                    precedes: 'Precedes',
                    follows: 'Follows'
                }, (initial.i18n && initial.i18n.relationTypes) || {});
                return typeLabels[type] || type;
            },

            addFiles(fileList) {
                for (var i = 0; i < fileList.length; i++) {
                    this.files.push(fileList[i]);
                }
            },

            handleDrop(event) {
                this.dragover = false;
                if (event.dataTransfer && event.dataTransfer.files) {
                    this.addFiles(event.dataTransfer.files);
                }
            },

            addPendingRelation() {
                if (!this.newRelationKey) return;
                this.pendingRelations.push({
                    issue_key: this.newRelationKey,
                    relation_type: this.newRelationType,
                    type_label: this._relationLabel(this.newRelationType)
                });
                this.newRelationKey = '';
                this.newRelationType = 'relates';
                this.showRelationForm = false;
            },

            _getMetadataFromRenderer() {
                // Collect metadata from nested metadataFieldRenderer component if present
                var el = this.$el.querySelector('[x-data*="metadataFieldRenderer"]');
                if (el && el._x_dataStack) {
                    for (var i = 0; i < el._x_dataStack.length; i++) {
                        var data = el._x_dataStack[i];
                        if (typeof data.getMetadataForSubmit === 'function') {
                            return data.getMetadataForSubmit();
                        }
                    }
                }
                return null;
            },

            /* Upload the chosen files to issue *issueId*, recorded in one history
               entry: *journalId* (the edit they came with) or the first file's. */
            async _uploadFiles(issueId, journalId) {
                var uploadJournalId = journalId || null;
                for (var i = 0; i < this.files.length; i++) {
                    var formData = new FormData();
                    formData.append('file', this.files[i]);
                    formData.append('container_type', 'Issue');
                    formData.append('container_id', issueId);
                    if (uploadJournalId) {
                        formData.append('journal_id', uploadJournalId);
                    }
                    try {
                        var upRes = await spFetch('/api/v1/attachments/', {
                            method: 'POST',
                            body: formData
                        });
                        if (upRes.ok) {
                            var upData = await upRes.json();
                            if (upData.journal_id) uploadJournalId = upData.journal_id;
                        }
                    } catch (_e) { /* best-effort */ }
                }
            },

            /* The create or update request body from the form's fields. */
            _payload() {
                var metadataVal = this._getMetadataFromRenderer();
                var payload = {
                    project_key: this.projectKey,
                    tracker_id: this.tracker_id,
                    subject: this.subject,
                    description: this.description || null,
                    status_id: this.status_id || null,
                    priority_id: this.priority_id || null,
                    assigned_to_id: this.assigned_to_id ? parseInt(this.assigned_to_id) : null,
                    start_date: this.start_date || null,
                    due_date: this.due_date || null,
                    estimated_hours: estimatedHours(this.est_hours, this.est_minutes),
                    original_estimate: toHours(this.orig_hours, this.orig_minutes),
                    remaining_estimate: toHours(this.rem_hours, this.rem_minutes),
                    done_ratio: this.done_ratio,
                    // Without set_issues_private the server applies the tracker's
                    // default on create and keeps the current value on edit.
                    is_private: this.canSetPrivate ? this.is_private : null,
                    fixed_version_id: this.version_id ? parseInt(this.version_id) : null
                };
                if (metadataVal !== null) {
                    payload.metadata = metadataVal;
                }
                return payload;
            },

            async _setParentForSubmit(payload) {
                this.parentError = '';
                var key = this.$root.querySelector('#issue-parent-key').value.trim().toUpperCase();
                if (key === this.parentKey) return true;
                if (!key) {
                    payload.parent_id = 0;
                    return true;
                }
                if (!/^[A-Z][A-Z0-9_]*-[0-9]+$/.test(key)) {
                    this.parentError = this.parentErrorText;
                    return false;
                }
                var parent;
                try {
                    var response = await spFetch('/api/v1/issues/' + encodeURIComponent(key) + '/');
                    if (!response.ok && response.status !== 403 && response.status !== 404) {
                        this.parentError = this.parentLookupFailedText;
                        return false;
                    }
                    parent = response.ok ? await response.json() : null;
                } catch (_e) {
                    this.parentError = this.parentLookupFailedText;
                    return false;
                }
                if (!parent || parent.project_key !== this.projectKey || parent.key === this.displayKey) {
                    this.parentError = this.parentErrorText;
                    return false;
                }
                payload.parent_id = parent.id;
                return true;
            },

            /* Changed dates go through the reschedule preview first. Applied, the
               cascade has written them: the edit then saves the other fields
               with the issue's new lock version. "Change only this issue" and a
               change that moves nothing else save as before; cancel stays here.
               The cascade writes the issue itself, so the form's lock version is
               checked first: an edit someone else saved meanwhile stops here, as
               the PATCH would (409), instead of being overwritten afterwards. */
            async _rescheduleBeforeEdit(payload) {
                var change = editDateChange(this);
                if (!change) return true;
                if ((await serverLockVersion(this.displayKey)) !== this.lockVersion) {
                    this.staleNotice = this.staleText;
                    return false;
                }
                var field = change.due_date ? this.$refs.dueDate : this.$refs.startDate;
                var result = await requestReschedule(field, {changes: [change], allowOnly: true, skipWhenSimple: true});
                if (result.action === 'cancelled') return false;
                if (result.action !== 'applied') return true;
                /* The issue page confirms the moves once the edit is saved (lib/page-notice.js). */
                this._datesNotice = savedNotice(result);
                if (change.start_date) delete payload.start_date;
                if (change.due_date) delete payload.due_date;
                this.savedStart = this.start_date;
                this.savedDue = this.due_date;
                /* The apply wrote this issue once: anything more is someone else's edit. */
                var now = await serverLockVersion(this.displayKey);
                this.lockVersion = now === this.lockVersion + 1 ? now : this.lockVersion;
                return true;
            },

            async _submitEdit(payload, tagNames) {
                this.staleNotice = '';
                this.saveError = '';
                this._datesNotice = '';
                if (!(await this._rescheduleBeforeEdit(payload))) return;
                payload.lock_version = this.lockVersion;
                var res = await spFetch('/api/v1/issues/' + this.displayKey + '/', {
                    method: 'PATCH',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(payload)
                });
                if (!res.ok) {
                    /* An applied cascade is written even when the rest of the edit is refused: say so. */
                    var done = this._datesNotice ? this._datesNotice + ' ' : '';
                    if (res.status === 409) {
                        this.staleNotice = done + this.staleText;
                    } else {
                        var body = await res.json().catch(function () { return {}; });
                        this.saveError = done + (body.errors?.[0]?.message || this.saveFailedText);
                    }
                    return;
                }
                /* Files chosen in the form are recorded with the edit */
                var updated = await res.json();
                await this._uploadFiles(updated.id, updated.journal_id);
                await sendBestEffort(spUrl('/api/v1/issues/' + this.displayKey + '/tags/'), 'PUT', {names: tagNames});
                /* Kept for the issue page's path: if the server redirects it (a changed key), the note is dropped. */
                var target = spUrl('/issue/' + this.displayKey + '/');
                keepPageNotice(this._datesNotice, target);
                window.location.href = target;
            },

            async _submitCreate(payload, tagNames, continueCreating) {
                /* Tags go with the create request: tagging an issue later
                   needs edit_issues, creating one with tags does not. */
                payload.tags = tagNames;
                var res = await spFetch('/api/v1/projects/' + this.projectKey + '/issues/', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(payload)
                });
                var data = await res.json();
                if (!data.key) return;

                /* Upload attachments, recorded in one history entry */
                await this._uploadFiles(data.id, null);

                /* Create pending relations */
                for (var j = 0; j < this.pendingRelations.length; j++) {
                    var rel = this.pendingRelations[j];
                    await sendBestEffort(spUrl('/api/v1/issues/' + data.key + '/relations/'), 'POST', {
                        issue_to_key: rel.issue_key,
                        relation_type: rel.relation_type
                    });
                }

                if (continueCreating) {
                    this._clearForNext();
                    return;
                }
                window.location.href = spUrl('/issue/' + data.key + '/');
            },

            /* Empty the form for the next issue ("create and continue"). */
            _clearForNext() {
                this.subject = '';
                this.description = '';
                var parentInput = this.$root.querySelector('#issue-parent-key');
                parentInput.value = '';
                parentInput.dispatchEvent(new Event('input'));
                this.files = [];
                this.pendingRelations = [];
                this.pendingTags = [];
                this.newRelationKey = '';
                this.showRelationForm = false;
            },

            async submitForm(continueCreating) {
                this.submitting = true;
                var payload = this._payload();
                var tagNames = (this.pendingTags || []).map(function (t) { return t.name; });
                try {
                    if (!(await this._setParentForSubmit(payload))) return;
                    if (this.mode === 'edit') {
                        await this._submitEdit(payload, tagNames);
                    } else {
                        await this._submitCreate(payload, tagNames, continueCreating);
                    }
                } catch (_e) {
                    /* request failed */
                } finally {
                    this.submitting = false;
                }
            }
        };
    }
