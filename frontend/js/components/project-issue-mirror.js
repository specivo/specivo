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
 */

var NOTIFY_MAX = 20;

// Server field path (after "settings.issue_mirror.") to the panel's field.
var SERVER_FIELDS = {
    enabled: 'enabled',
    tracker_id: 'tracker_id',
    assignee_id: 'assignee',
    private: 'private',
    notify_user_ids: 'notify'
};

// The id of each field's control, focused when it holds the first error.
var FIELD_IDS = {
    enabled: 'sp-mirror-enabled',
    tracker_id: 'sp-mirror-tracker',
    assignee: 'sp-mirror-assignee',
    private: 'sp-mirror-private',
    notify: 'sp-mirror-notify'
};

/** The panel field a server error path names, or '' for one the panel does not show. */
export function mirrorErrorField(path) {
    var prefix = 'settings.issue_mirror.';
    if (typeof path !== 'string' || path.indexOf(prefix) !== 0) return '';
    var name = path.slice(prefix.length).split('.')[0];
    return SERVER_FIELDS[name] || '';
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

/**
 * The `issue_mirror` block saved for *form*. It replaces the *stored* one as a whole, so
 * what this panel has no fields for (rules, filters, milestones) is sent back as it was.
 */
export function mirrorBlock(form, stored) {
    var tracker = parseInt(form.tracker_id, 10);
    return Object.assign({}, stored || {}, {
        version: 1,
        enabled: !!form.enabled,
        tracker_id: tracker > 0 ? tracker : null,
        assignee_id: form.assignee ? form.assignee.id : null,
        private: !!form.private,
        comments: form.comments !== false,
        notify_user_ids: form.notify.map(function (p) { return p.id; })
    });
}

// The people this page knows by id: the page data, plus everyone picked since. A panel is
// rebuilt each time it opens, so a person saved a moment ago must not come back "unknown".
var knownPeople = null;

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

function fill(template, values) {
    return String(template || '').replace(/\{(\w+)\}/g, function (all, key) {
        return Object.prototype.hasOwnProperty.call(values, key) ? values[key] : all;
    });
}

export function projectIssueMirror() {
    return {
        cfg: {},
        msg: {},
        form: { enabled: false, tracker_id: '', assignee: null, private: false, comments: true, notify: [] },
        stored: null,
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
            this._load();
        },

        /* A picked person, remembered for this page. */
        _picked(detail, id) {
            var person = { id: id, label: detail.label || this.msg.unknownPerson, secondary: detail.secondary || '', avatar_url: '', unknown: !detail.label };
            rememberPerson(knownPeople, person);
            return person;
        },

        /* The form from the row's stored block. */
        _load() {
            var people = knownPeople || this.cfg.people || {};
            var unknown = this.msg.unknownPerson;
            var s = (this.r.settings && this.r.settings.issue_mirror) || null;
            this.stored = s;
            this.form = {
                enabled: !!(s && s.enabled),
                tracker_id: s && s.tracker_id ? String(s.tracker_id) : '',
                assignee: s && s.assignee_id ? mirrorPerson(s.assignee_id, people, unknown) : null,
                private: !!(s && s.private),
                comments: !(s && s.comments === false),
                notify: (s && s.notify_user_ids ? s.notify_user_ids : []).map(function (id) { return mirrorPerson(id, people, unknown); })
            };
            this.errors = {};
            this.notifyUserIds = [];
            this.submitted = false;
        },

        /* Turning mirroring on for the first time suggests the current user as the person to tell. */
        onEnabled() {
            this._clear('enabled');
            var me = this.cfg.me;
            if (this.form.enabled && !this.stored && this.form.notify.length === 0 && me && me.id) {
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
            return this.form.enabled || Object.keys(this.errors).some(function (f) { return f !== 'enabled'; });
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

        _focusFirstError() {
            var self = this;
            var first = Object.keys(FIELD_IDS).find(function (f) { return self.errorFor(f); });
            // A refused person: their remove button, the one thing that fixes it.
            if (first === 'notify' && this.notifyUserIds.length) {
                this._focusLater('sp-mirror-notify-remove-' + this.notifyUserIds[0]);
            } else if (first === 'assignee' && this.form.assignee) {
                this._focusLater('sp-mirror-assignee-clear');
            } else if (first) {
                this._focusLater(FIELD_IDS[first]);
            }
        },

        /** Put the field errors of an error body on their fields; true when at least one landed. */
        _serverErrors(body) {
            var found = mirrorServerErrors(body, this.form.notify, this.msg);
            this.errors = found.errors;
            this.notifyUserIds = found.notifyUserIds;
            return Object.keys(found.errors).length > 0;
        },

        async _say(text, failed) {
            this.message = '';
            await this.$nextTick();
            this.failed = failed;
            this.message = text;
        },

        /* ---- Saving ---- */

        async save() {
            if (this.saving) return;
            this.submitted = true;
            this.errors = {};
            this.notifyUserIds = [];
            this.message = '';
            if (Object.keys(this._clientErrors()).length > 0) {
                this._focusFirstError();
                return;
            }
            this.saving = true;
            var settings = Object.assign({}, this.r.settings || {}, { issue_mirror: mirrorBlock(this.form, this.stored) });
            var url = spUrl('/api/v1/projects/' + encodeURIComponent(this.projectKey) + '/repositories/' + this.r.id + '/');
            try {
                var res = await spFetch(url, {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ settings: settings })
                });
                var body = await res.json().catch(function () { return {}; });
                if (res.ok) {
                    this.stored = body.settings ? body.settings.issue_mirror : null;
                    this.submitted = false;
                    this._store(body);
                    await this._say(this.form.enabled ? this.msg.savedOn : this.msg.savedOff, false);
                } else if (this._serverErrors(body)) {
                    await this._say(this.msg.fixFields, true);
                    this._focusFirstError();
                } else {
                    var text = (body.errors && body.errors[0] && body.errors[0].message) || this.msg.saveFailed;
                    await this._say(text, true);
                }
            } catch (_e) {
                await this._say(this.msg.connectFailed, true);
            }
            this.saving = false;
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
    };
}
