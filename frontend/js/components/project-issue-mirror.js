/**
 * Project settings, Repositories tab: the "Mirror issues" panel of one
 * repository row (pages/projects/_repository_issue_mirror.html).
 *
 * The panel sits inside a row of `projectRepositories`, so `r` (the row) and
 * the parent's `_store()`, `openLog()` and `projectKey` come from the enclosing
 * scope. The page data it needs beyond the row (trackers, the names of the
 * people already chosen, the current user, messages) is a JSON block,
 * `#sp-issue-mirror-data`, so the template holds no expressions.
 *
 * Saving sends PATCH /api/v1/projects/{key}/repositories/{id}/ with the row's
 * current settings and the new `issue_mirror` block, which replaces the stored
 * one as a whole. Field errors from the server (`settings.issue_mirror.*`) are
 * shown on their fields until that field changes; nothing typed is lost.
 *
 * The PATCH names the settings the form was filled from (`settings_version`).
 * When someone saved others meanwhile the server refuses it (409): the form
 * stays as it is, and the person chooses between the saved settings and their own.
 *
 * The rules with their filters, and "Try with an issue", are parts of their own
 * (issue-mirror-rules.js, issue-mirror-trial.js), mixed in below; so is the key for issues
 * that are already open (issue-mirror-replay.js).
 */
import { fill, ruleBlock, ruleClientErrors, ruleRows, ruleServerErrors } from '../lib/issue-mirror-rules.js';
import { issueMirrorReplayPart } from './issue-mirror-replay.js';
import { issueMirrorRulesPart } from './issue-mirror-rules.js';
import { issueMirrorTrialPart } from './issue-mirror-trial.js';

var NOTIFY_MAX = 20;

// Server field path (after "settings.issue_mirror.") to the panel's field.
var SERVER_FIELDS = {
    enabled: 'enabled',
    tracker_id: 'tracker_id',
    assignee_id: 'assignee',
    private: 'private',
    notify_user_ids: 'notify',
    'filters.with_labels': 'with_labels',
    'filters.without_labels': 'without_labels'
};

// The id of each field's control, focused when it holds the first error.
var FIELD_IDS = {
    enabled: 'sp-mirror-enabled',
    tracker_id: 'sp-mirror-tracker',
    assignee: 'sp-mirror-assignee',
    private: 'sp-mirror-private',
    notify: 'sp-mirror-notify',
    with_labels: 'sp-mirror-with_labels',
    without_labels: 'sp-mirror-without_labels'
};

/** The panel field a server error path names, or '' for one the panel does not show. */
export function mirrorErrorField(path) {
    // A save names the block by its place in the settings, a trial sends it alone.
    var found = /^(?:settings\.)?issue_mirror\.(.+)$/.exec(typeof path === 'string' ? path : '');
    if (!found) return '';
    var parts = found[1].split('.');
    return SERVER_FIELDS[parts[0]] || SERVER_FIELDS[parts.slice(0, 2).join('.')] || '';
}

// Why a person on the notify list was refused (details.reason of a notify_user_ids.<n> error),
// to the message key the panel shows for it. The server's message is used for any other reason.
var NOTIFY_REASONS = {
    cannot_see_private_issues: 'notifyCannotSeePrivate',
    cannot_see_issues: 'notifyCannotSeeIssues',
    not_a_person: 'notifyNotAPerson',
    unknown_person: 'notifyUnknownPerson'
};

// A failed delivery's reason code (delivery log) to the message key the status shows.
var FAILURE_REASONS = {
    permanent_error: 'failPermanent',
    attempts_exhausted: 'failExhausted',
    tracker_requires_metadata: 'failTrackerMetadata'
};

// The same for the other fields with reasons of their own (tracker_id, assignee_id).
var FIELD_REASONS = {
    tracker_id: { tracker_requires_metadata: 'trackerRequiresMetadata' },
    assignee: { unknown_person: 'assigneeUnknownPerson' }
};

/**
 * The panel's field errors from an error body: {errors: {field: message}, notifyUserIds}.
 *
 * Keyed on each error's `field` and `details.reason` (and, for the notify list,
 * `details.user_id`), never on the server's wording. *notify* is the list that was sent
 * ([{id, label}]); *msg* the panel's messages. The first error of a field gives its text;
 * every refused person on the notify list is collected, so all of them are marked.
 */
export function mirrorServerErrors(body, notify, msg) {
    var errors = {};
    var notifyUserIds = [];
    ((body && body.errors) || []).forEach(function (err) {
        var field = mirrorErrorField(err.field);
        if (!field) return;
        var text = String(err.message || '').replace(/^Value error, /, '');
        if (field === 'notify') {
            var refused = notifyRefusal(err, notify, msg);
            if (refused.person && notifyUserIds.indexOf(refused.person.id) === -1) notifyUserIds.push(refused.person.id);
            text = refused.text || text;
        } else if (FIELD_REASONS[field]) {
            var key = FIELD_REASONS[field][(err.details || {}).reason];
            if (key && msg && msg[key]) text = msg[key];
        }
        if (text && !errors[field]) errors[field] = text;
    });
    return { errors: errors, notifyUserIds: notifyUserIds };
}

/* The person a notify_user_ids.<n> error refers to (by details.user_id, else by index) and
   the panel's message for its reason; text is '' when the panel has none of its own. */
function notifyRefusal(err, notify, msg) {
    var details = err.details || {};
    var list = notify || [];
    var person = details.user_id ? list.find(function (p) { return p.id === details.user_id; }) : null;
    if (!person) person = list[parseInt(String(err.field).split('.').pop(), 10)] || null;
    var key = NOTIFY_REASONS[details.reason];
    var text = person && key && msg && msg[key] ? fill(msg[key], { name: person.label }) : '';
    return { person: person || null, text: text };
}

/**
 * A person as the panel shows them, from the page's people map.
 *
 * The map leaves out the people the viewer may not see, so a stored id can be missing:
 * that person is shown as *unknown* ("Unknown person"), still removable, never as a raw id.
 */
export function mirrorPerson(id, people, unknown) {
    var p = (people && people[String(id)]) || {};
    var name = p.display_name || p.login || unknown || '?';
    return {
        id: id,
        label: name,
        secondary: p.login && p.login !== name ? p.login : '',
        avatar_url: p.avatar_url || '',
        unknown: !(p.display_name || p.login)
    };
}

/** A tag that a rule adds, from the page's tag map; *unknown* names one deleted since. */
export function mirrorTag(id, tags, unknown) {
    var tag = (tags && tags[String(id)]) || null;
    return { id: id, label: tag ? tag.name : unknown || '?', unknown: !tag };
}

/** The `issue_mirror` block saved for *form*. It replaces the *stored* one as a whole. */
export function mirrorBlock(form, stored) {
    var tracker = parseInt(form.tracker_id, 10);
    return Object.assign({}, stored || {}, {
        version: 1,
        enabled: !!form.enabled,
        tracker_id: tracker > 0 ? tracker : null,
        assignee_id: form.assignee ? form.assignee.id : null,
        private: !!form.private,
        comments: form.comments !== false,
        notify_user_ids: form.notify.map(function (p) { return p.id; }),
        rules: ruleBlock(form.rules),
        milestones: !!form.milestones,
        filters: {
            with_labels: form.filters.with_labels.slice(),
            without_labels: form.filters.without_labels.slice(),
            skip_bots: !!form.filters.skip_bots
        }
    });
}

/* JSON with sorted keys: the page's own data and the API's answers order them differently. */
function canonical(value) {
    return JSON.stringify(value || null, function (_key, part) {
        if (!part || typeof part !== 'object' || Array.isArray(part)) return part;
        return Object.keys(part).sort().reduce(function (out, key) { out[key] = part[key]; return out; }, {});
    });
}

/**
 * The settings and their version that a save starts from. *row* is the repository as the page
 * has it now; it counts while its mirror block is still the one the form was filled from
 * (*loaded*), so an edit of its other settings on this page does not stand in the way.
 */
export function savedFrom(row, loaded) {
    var current = (row.settings && row.settings.issue_mirror) || null;
    return canonical(current) === canonical(loaded.block) ? { settings: row.settings, version: row.settings_version, block: loaded.block } : loaded;
}

// The people this page knows by id: the page data, plus everyone picked since. A panel is
// rebuilt each time it opens, so a person saved a moment ago must not come back "unknown".
var knownPeople = null;
// The same for the tags that rules add.
var knownTags = null;

/** Remember *person* ({id, label, secondary}) for the panels opened later on this page. */
export function rememberPerson(people, person) {
    if (!person || person.unknown) return;
    people[String(person.id)] = { display_name: person.label, login: person.secondary || person.label, avatar_url: person.avatar_url || '' };
}

function readConfig() {
    var el = document.getElementById('sp-issue-mirror-data');
    if (!el) return {};
    try {
        return JSON.parse(el.textContent) || {};
    } catch (_e) {
        return {};
    }
}

function formOf(block, person, tag) {
    var s = block || {};
    var filters = s.filters || {};
    return {
        enabled: !!s.enabled,
        tracker_id: s.tracker_id ? String(s.tracker_id) : '',
        assignee: s.assignee_id ? person(s.assignee_id) : null,
        private: !!s.private,
        comments: s.comments !== false,
        notify: (s.notify_user_ids || []).map(function (id) { return person(id); }),
        rules: ruleRows(s.rules, function (target, id) { return target === 'tag' ? tag(id) : person(id); }),
        milestones: !!s.milestones,
        filters: {
            with_labels: (filters.with_labels || []).slice(),
            without_labels: (filters.without_labels || []).slice(),
            skip_bots: !!filters.skip_bots
        }
    };
}

export function projectIssueMirror() {
    return Object.assign(issueMirrorRulesPart(), issueMirrorTrialPart(), issueMirrorReplayPart(), {
        cfg: {},
        msg: {},
        form: formOf(null),
        // The settings the form was filled from: {settings, version, block}.
        loaded: { settings: {}, version: null, block: null },
        // The server refused the save, because someone saved other settings meanwhile.
        conflict: false,
        errors: {},
        // The people on the notify list the server refused, marked on their chips.
        notifyUserIds: [],
        submitted: false,
        saving: false,
        failed: false,
        message: '',

        init() {
            this.cfg = readConfig();
            this.msg = this.cfg.i18n || {};
            if (knownPeople === null) knownPeople = Object.assign({}, this.cfg.people || {});
            if (knownTags === null) knownTags = Object.assign({}, this.cfg.tags || {});
            this._load(this.r);
            // A result is about the form it was asked for.
            var self = this;
            this.$watch('form', function () { self.forgetTrial(); });
        },

        /* A picked person, remembered for this page. */
        _picked(detail, id) {
            var person = { id: id, label: detail.label || this.msg.unknownPerson, secondary: detail.secondary || '', avatar_url: '', unknown: !detail.label };
            rememberPerson(knownPeople, person);
            return person;
        },

        /* A picked tag, remembered for this page. */
        _pickedTag(detail, id) {
            if (detail.label) (knownTags || {})[String(id)] = { name: detail.label };
            return this._tagName(id);
        },

        _personName(id) {
            return mirrorPerson(id, knownPeople || this.cfg.people, this.msg.unknownPerson);
        },

        _tagName(id) {
            return mirrorTag(id, knownTags || this.cfg.tags, this.msg.unknownTag);
        },

        /* The form from the stored block of *row*. */
        _load(row) {
            this._loadedFrom(row);
            this.form = formOf(this.loaded.block, this._personName.bind(this), this._tagName.bind(this));
            this._forgetErrors();
            this.submitted = false;
            this.rulesChecked = false;
            this.labelDraft = { with_labels: '', without_labels: '' };
            this.forgetTrial();
            this._forgetTryError();
        },

        _loadedFrom(row) {
            var settings = row.settings || {};
            this.loaded = { settings: settings, version: row.settings_version || null, block: settings.issue_mirror || null };
            this.conflict = false;
        },

        _forgetErrors() {
            this.errors = {};
            this.notifyUserIds = [];
            this.ruleErrors = {};
        },

        /* Turning mirroring on for the first time suggests the current user as the person to tell. */
        onEnabled() {
            this._clear('enabled');
            var me = this.cfg.me;
            if (this.form.enabled && !this.loaded.block && this.form.notify.length === 0 && me && me.id) {
                var person = mirrorPerson(me.id, { [String(me.id)]: me }, this.msg.unknownPerson);
                rememberPerson(knownPeople || {}, person);
                this.form.notify = [person];
            }
        },

        onTracker() {
            this._clear('tracker_id');
        },

        onPrivate() {
            this._clear('private');
        },

        pickAssignee(detail) {
            var id = parseInt(detail && detail.value, 10);
            if (!(id > 0)) return;
            this.form.assignee = this._picked(detail, id);
            this._clear('assignee');
            this._focusLater('sp-mirror-assignee-clear');
        },

        clearAssignee() {
            this.form.assignee = null;
            this._clear('assignee');
            this._focusLater('sp-mirror-assignee');
        },

        /* The fields stay shown while one holds an error: the notify list is checked even with mirroring off. */
        showFields() {
            return this.form.enabled || this._firstRuleError() !== ''
                || Object.keys(this.errors).some(function (f) { return f !== 'enabled'; });
        },

        notifyFull() {
            return this.form.notify.length >= NOTIFY_MAX;
        },

        addNotify(detail) {
            var id = parseInt(detail && detail.value, 10);
            if (!(id > 0) || this.notifyFull()) return;
            if (this.form.notify.some(function (p) { return p.id === id; })) return;
            this.form.notify.push(this._picked(detail, id));
            this._clear('notify');
            if (this.notifyFull()) this._focusLater('sp-mirror-notify-list');
        },

        removeNotify(person) {
            this.form.notify = this.form.notify.filter(function (p) { return p.id !== person.id; });
            this._clear('notify');
            this._focusLater(this.notifyFull() ? 'sp-mirror-notify-list' : 'sp-mirror-notify');
        },

        notifyRefused(person) {
            return this.notifyUserIds.indexOf(person.id) !== -1;
        },

        /* The default assignee the server refused: their chip is marked like a refused person. */
        assigneeRefused() {
            return !!(this.form.assignee && this.errors.assignee);
        },

        removeLabel(person) {
            return fill(this.msg.remove, { name: person.label });
        },

        notifyCount() {
            return fill(this.msg.notifyCount, { count: this.form.notify.length, max: NOTIFY_MAX });
        },

        /* ---- Errors ---- */

        _hasClientErrors() {
            return Object.keys(this._clientErrors()).length > 0 || Object.keys(ruleClientErrors(this.form.rules)).length > 0;
        },

        _clientErrors() {
            var out = {};
            if (this.form.enabled && !(parseInt(this.form.tracker_id, 10) > 0)) out.tracker_id = this.msg.errTracker;
            return out;
        },

        errorFor(field) {
            if (this.errors[field]) return this.errors[field];
            return this.submitted ? (this._clientErrors()[field] || '') : '';
        },

        invalid(field) {
            return this.errorFor(field) ? 'true' : null;
        },

        describedBy(field, hint) {
            var ids = hint ? [hint] : [];
            if (this.errorFor(field)) ids.push(FIELD_IDS[field] + '-error');
            return ids.length ? ids.join(' ') : null;
        },

        _clear(field) {
            if (field === 'notify') this.notifyUserIds = [];
            if (this.errors[field]) {
                var next = Object.assign({}, this.errors);
                delete next[field];
                this.errors = next;
            }
        },

        _focusLater(id) {
            this.$nextTick(function () {
                var el = document.getElementById(id);
                if (el) el.focus();
            });
        },

        /* The id of the control that fixes the first error shown, or ''. */
        _firstErrorId() {
            var self = this;
            var first = Object.keys(FIELD_IDS).find(function (f) { return self.errorFor(f); });
            // A refused person: their remove button, the one thing that fixes it.
            if (first === 'notify' && this.notifyUserIds.length) return 'sp-mirror-notify-remove-' + this.notifyUserIds[0];
            if (first === 'assignee' && this.form.assignee) return 'sp-mirror-assignee-clear';
            return first ? FIELD_IDS[first] : this._firstRuleError();
        },

        _focusFirstError() {
            var id = this._firstErrorId();
            if (id) this._focusLater(id);
        },

        /* The rows and people as they are sent: the server's errors count in these lists. */
        _sent() {
            return { rules: this._sentRules(), notify: this.form.notify.slice() };
        },

        /** Put the field errors of an error body on their fields; true when at least one landed. */
        _serverErrors(body, sent) {
            var found = mirrorServerErrors(body, sent.notify, this.msg);
            this.errors = found.errors;
            this.notifyUserIds = found.notifyUserIds;
            this.ruleErrors = ruleServerErrors(body, sent.rules, this.msg);
            return Object.keys(found.errors).length + Object.keys(this.ruleErrors).length > 0;
        },

        async _say(text, failed) {
            this.message = '';
            await this.$nextTick();
            this.failed = failed;
            this.message = text;
        },

        /* ---- Saving ---- */

        _block() {
            return mirrorBlock(this.form, this.loaded.block);
        },

        /* A request about this repository; *path* is below its own address. */
        _request(method, path, payload) {
            var url = spUrl('/api/v1/projects/' + encodeURIComponent(this.projectKey) + '/repositories/' + this.r.id + '/' + path);
            var options = { method: method };
            if (payload !== undefined) {
                options.headers = { 'Content-Type': 'application/json' };
                options.body = JSON.stringify(payload);
            }
            return spFetch(url, options);
        },

        async save() {
            if (this.saving) return;
            this._addTypedLabels();
            this.submitted = true;
            this._forgetErrors();
            this.message = '';
            if (this._hasClientErrors()) {
                await this._say(this.msg.fixFields, true);
                this._focusFirstError();
                return;
            }
            this.saving = true;
            try {
                await this._send();
            } catch (_e) {
                await this._say(this.msg.connectFailed, true);
            }
            this.saving = false;
        },

        async _send() {
            var from = savedFrom(this.r, this.loaded);
            var settings = Object.assign({}, from.settings || {}, { issue_mirror: this._block() });
            var sent = this._sent();
            var res = await this._request('PATCH', '', { settings: settings, settings_version: from.version });
            var body = await res.json().catch(function () { return {}; });
            var first = (body.errors && body.errors[0]) || {};
            if (res.ok) {
                this._loadedFrom(body);
                this.submitted = false;
                this.rulesChecked = false;
                this._store(body);
                await this._say(this.form.enabled ? this.msg.savedOn : this.msg.savedOff, false);
            } else if (first.code === 'repository_settings_changed') {
                this.conflict = true;
                this._focusLater('sp-mirror-conflict');
            } else if (this._serverErrors(body, sent)) {
                await this._say(this.msg.fixFields, true);
                this._focusFirstError();
            } else {
                await this._say(first.message || this.msg.saveFailed, true);
            }
        },

        /* After a conflict. The saved settings take the place of what is in the form... */
        async useSaved() {
            var row = await this._fetchRow();
            if (!row) return;
            this._load(row);
            this._store(row);
            await this._say(this.msg.loadedSaved, false);
            this._focusLater('sp-mirror-title');
        },

        /* ... or the form is saved in place of them, by a person who was told. */
        async useMine() {
            var row = await this._fetchRow();
            if (!row) return;
            this._loadedFrom(row);
            this._store(row);
            await this.save();
            if (!this.conflict && !this._firstErrorId()) this._focusLater('sp-mirror-save');
        },

        /* The repository as it is saved now; null, with a message, when it cannot be read. */
        async _fetchRow() {
            if (this.saving) return null;
            this.saving = true;
            var row = null;
            try {
                var res = await this._request('GET', '');
                if (res.ok) row = await res.json();
                else await this._say(this.msg.loadFailed, true);
            } catch (_e) {
                await this._say(this.msg.connectFailed, true);
            }
            this.saving = false;
            return row;
        },

        /* ---- Status of the row ---- */

        status() {
            return this.r.issue_mirror_status || null;
        },

        privateRepoWarning() {
            return this.r.repository_private === true && this.cfg.projectPublic === true;
        },

        lastIssueUrl() {
            var s = this.status();
            return s && s.last_issue ? spUrl('/issue/' + encodeURIComponent(s.last_issue.key) + '/') : '';
        },

        /* The last failure's reason in words; the code itself for one the panel has no words for. */
        failureText() {
            var s = this.status();
            var reason = s && s.last_failure ? s.last_failure.reason : '';
            var key = FAILURE_REASONS[reason];
            return (key && this.msg[key]) || reason;
        },

        when(iso) {
            return iso ? spFormatDate(iso, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '';
        }
    });
}
