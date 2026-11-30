/* The Notifications card of /my/preferences/ (component notificationPreferences).

   Holds the user's notification preferences as GET /api/v1/notification-preferences/
   answers them (the page renders that document into the config) and saves the
   whole card with one PUT to the same URL:

     categories    the global grid: in-app and e-mail per category
     projects      per-project overrides: only the rows that differ from the
                   global grid (none: null), one removed from the list as null
     agent_activity, email_delay_minutes, live_announcements

   Mentions and assignments always reach the inbox: that cell is checked and
   disabled, and the payload always sends it on (the API refuses it off).

   A project stores only the rows (categories) that differ from the global
   grid. Every other row of its grid shows the current global choice, follows
   it when the global grid changes, and is marked "Same as above". Editing a
   row so it differs makes it an override; editing it back makes it inherited
   again. Only projects whose overrides changed in this visit (or that were
   added or removed) are sent; the rest keep their stored rows.

   Config (from the template):
     prefs         the effective document (GET's answer)
     projectNames  {KEY: name} for the projects in prefs.projects
     i18n          saved, saveFailed, errorWithMessage, connectFailed,
                   delayInvalid, added, removed, alreadyListed (%(project)s) */

var CATEGORIES = ['direct', 'comments', 'changes'];

function channels(src, fallback) {
    var c = src || fallback || {};
    return { in_app: c.in_app !== false, email: !!c.email };
}

function same(a, b) {
    return !!a && !!b && a.in_app === b.in_app && a.email === b.email;
}

/* A stable text of a project's overrides, to tell whether they changed. */
function signature(own) {
    return JSON.stringify(Object.keys(own).sort().map(function (cat) {
        return [cat, own[cat].in_app, own[cat].email];
    }));
}

function grid(src, fallback) {
    var out = {};
    CATEGORIES.forEach(function (cat) {
        out[cat] = channels(src && src[cat], fallback && fallback[cat]);
    });
    out.direct.in_app = true;
    return out;
}

export function notificationPreferences(config) {
    var cfg = config || {};
    var i18n = Object.assign({
        saved: 'Notification settings saved.',
        saveFailed: 'Failed to save',
        errorWithMessage: 'Error: %(message)s',
        connectFailed: 'Unable to connect.',
        delayInvalid: 'Enter a whole number of minutes from 0 to 60.',
        added: '%(project)s added. Its rows follow the ones above until you change them.',
        removed: '%(project)s removed. Save to apply.',
        alreadyListed: '%(project)s is already in the list.'
    }, cfg.i18n || {});

    return {
        global: grid(null, null),
        // Categories the grid does not show (system), kept as they are.
        globalHidden: {},
        agentActivity: 'all',
        emailDelay: '10',
        liveAnnouncements: true,
        projects: [],
        removed: [],
        saving: false,
        message: '',
        messageError: false,
        delayError: false,

        init() {
            this._load(cfg.prefs || {}, cfg.projectNames || {});
        },

        _load(prefs, names) {
            var self = this;
            var cats = prefs.categories || {};
            this.global = grid(cats, null);
            this.globalHidden = {};
            Object.keys(cats).forEach(function (cat) {
                if (CATEGORIES.indexOf(cat) === -1) self.globalHidden[cat] = channels(cats[cat]);
            });
            this.agentActivity = prefs.agent_activity || 'all';
            this.emailDelay = String(prefs.email_delay_minutes === undefined ? 10 : prefs.email_delay_minutes);
            this.liveAnnouncements = prefs.live_announcements !== false;
            var known = {};
            this.projects.forEach(function (p) { known[p.key] = p; });
            var projects = prefs.projects || {};
            this.projects = Object.keys(projects).sort().map(function (key) {
                var stored = projects[key] || {};
                var hidden = {};
                Object.keys(stored).forEach(function (cat) {
                    if (CATEGORIES.indexOf(cat) === -1) hidden[cat] = channels(stored[cat]);
                });
                var before = known[key];
                var shown = grid(stored, cats);
                var storedOwn = {};
                var own = {};
                CATEGORIES.forEach(function (cat) {
                    if (!stored[cat]) return;
                    storedOwn[cat] = channels(stored[cat]);
                    // A stored row equal to the global row is inherited (and dropped on the next save).
                    if (!same(shown[cat], self.global[cat])) own[cat] = channels(shown[cat]);
                });
                return {
                    key: key,
                    name: names[key] || (before && before.name) || key,
                    open: !!(before && before.open),
                    grid: shown,
                    hidden: hidden,
                    // The rows that differ from the global grid: what the project overrides.
                    own: own,
                    // What the server holds, so an unchanged project is left out of the PUT.
                    stored: signature(storedOwn),
                    added: false
                };
            });
            this.removed = [];
        },

        /* ---- Inherited cells ---- */

        /* A row the project does not override follows the global grid. */
        isInherited(project, category) {
            return !project.own[category];
        },

        globalChanged() {
            var self = this;
            this.projects.forEach(function (p) {
                var own = Object.assign({}, p.own);
                CATEGORIES.forEach(function (cat) {
                    if (!own[cat]) {
                        p.grid[cat] = channels(self.global[cat]);
                    } else if (same(own[cat], self.global[cat])) {
                        // The global row now matches the override: it is inherited again.
                        delete own[cat];
                    }
                });
                p.grid.direct.in_app = true;
                p.own = own;
            });
        },

        /* A cell of a project's grid changed: its row is an override while it differs from the global row. */
        projectRowChanged(project, event) {
            var cell = event && event.target && event.target.getAttribute('data-np-cell');
            if (!cell) return;
            var cat = cell.split('-')[0];
            if (CATEGORIES.indexOf(cat) === -1) return;
            var own = Object.assign({}, project.own);
            var row = channels(project.grid[cat]);
            if (cat === 'direct') row.in_app = true;
            if (same(row, this.global[cat])) delete own[cat]; else own[cat] = row;
            project.own = own;
        },

        _changed(project) {
            return project.added || signature(project.own) !== project.stored;
        },

        /* ---- Labels ---- */

        projectLabel(project) {
            return project.name && project.name !== project.key ? project.name + ' (' + project.key + ')' : project.key;
        },

        cellLabel(project, category, channel) {
            return project.key + ': ' + category + ', ' + channel;
        },

        _fill(template, project) {
            return template.replace('%(project)s', this.projectLabel(project));
        },

        _say(text, isError) {
            this.message = text;
            this.messageError = !!isError;
        },

        /* ---- Projects ---- */

        addProject(detail) {
            if (!detail || !detail.value) return;
            var key = String(detail.value).toUpperCase();
            var existing = this.projects.find(function (p) { return p.key === key; });
            if (existing) {
                existing.open = true;
                this._say(this._fill(i18n.alreadyListed, existing), false);
                this._focusProject(key);
                return;
            }
            var project = {
                key: key,
                name: detail.label || key,
                open: true,
                grid: grid(this.global, null),
                hidden: {},
                own: {},
                stored: signature({}),
                added: true
            };
            this.projects.push(project);
            this.projects.sort(function (a, b) { return a.key < b.key ? -1 : (a.key > b.key ? 1 : 0); });
            this.removed = this.removed.filter(function (k) { return k !== key; });
            this._say(this._fill(i18n.added, project), false);
            this._focusProject(key);
        },

        removeProject(project) {
            // Resolve the root now: the button that called this is about to leave the DOM.
            var root = this.$root;
            var idx = this.projects.indexOf(project);
            if (idx === -1) return;
            this.projects.splice(idx, 1);
            if (this.removed.indexOf(project.key) === -1) this.removed.push(project.key);
            this._say(this._fill(i18n.removed, project), false);
            // Focus moves to the next project's summary, else the "Add project" field.
            var next = this.projects[idx] || this.projects[idx - 1];
            var self = this;
            this.$nextTick(function () {
                var target = next ? self._summary(next.key, root) : root.querySelector('.sp-np-add input');
                if (target) target.focus();
            });
        },

        toggleProject(project, event) {
            // <details> keeps its own state; mirror it so a reload of the list keeps it.
            project.open = event.target.open;
        },

        _summary(key, root) {
            return (root || this.$root).querySelector('[data-np-project="' + key + '"] summary');
        },

        _focusProject(key) {
            var root = this.$root;
            var self = this;
            this.$nextTick(function () {
                var el = self._summary(key, root);
                if (el) el.focus();
            });
        },

        /* ---- Saving ---- */

        _delayMinutes() {
            var text = String(this.emailDelay).trim();
            if (!/^\d+$/.test(text)) return null;
            var n = parseInt(text, 10);
            return n >= 0 && n <= 60 ? n : null;
        },

        _payload(delay) {
            var categories = {};
            var self = this;
            CATEGORIES.forEach(function (cat) { categories[cat] = channels(self.global[cat]); });
            categories.direct.in_app = true;
            Object.keys(this.globalHidden).forEach(function (cat) { categories[cat] = self.globalHidden[cat]; });
            var projects = {};
            // Only projects whose overrides changed (or that were added); the rest are left out.
            this.projects.forEach(function (p) {
                if (!self._changed(p)) return;
                var cats = {};
                Object.keys(p.own).forEach(function (cat) { cats[cat] = channels(p.own[cat]); });
                if (cats.direct) cats.direct.in_app = true;
                Object.keys(p.hidden).forEach(function (cat) { cats[cat] = p.hidden[cat]; });
                // No row differs from the global grid: nothing to store for the project.
                projects[p.key] = Object.keys(cats).length ? cats : null;
            });
            this.removed.forEach(function (key) { projects[key] = null; });
            return {
                categories: categories,
                projects: projects,
                agent_activity: this.agentActivity,
                email_delay_minutes: delay,
                live_announcements: !!this.liveAnnouncements
            };
        },

        async save() {
            if (this.saving) return;
            var delay = this._delayMinutes();
            this.delayError = delay === null;
            if (this.delayError) {
                this._say(i18n.delayInvalid, true);
                var field = this.$root.querySelector('#sp-np-delay');
                if (field) field.focus();
                return;
            }
            this.saving = true;
            this._say('', false);
            try {
                var res = await spFetch('/api/v1/notification-preferences/', {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(this._payload(delay))
                });
                if (res.ok) {
                    var names = {};
                    this.projects.forEach(function (p) { names[p.key] = p.name; });
                    this._load(await res.json(), names);
                    this._say(i18n.saved, false);
                } else {
                    var detail = i18n.saveFailed;
                    try {
                        var data = await res.json();
                        detail = (data.errors && data.errors[0] && data.errors[0].message) || detail;
                    } catch (_e) { /* keep the generic message */ }
                    this._say(i18n.errorWithMessage.replace('%(message)s', detail), true);
                }
            } catch (_e) {
                this._say(i18n.connectFailed, true);
            }
            this.saving = false;
        }
    };
}
