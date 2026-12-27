/**
 * Project settings "Repositories" tab: connect forge repositories (GitHub,
 * GitLab, Gitea, Forgejo), show the hook URL and secret once with setup hints,
 * rotate the secret, enable/disable, edit, delete, and read the delivery log.
 *
 * The secret reaches the page only in the response that set it (create and
 * rotate-secret) and is shown once in a reveal panel. All user-visible strings
 * come from the template (`initial.i18n`, `initial.providerLabels`).
 *
 * The form also holds what the repository may change on issues: commit
 * commands (fixing status, time logging) and merge automation with the role
 * `$git` holds. Picking a role other than the Automation role needs
 * `manage_members` (`initial.canPickRole`). `ignore_external_pull_requests`
 * (on unless the stored settings say false) skips pull requests from forks
 * and outsiders until they are merged.
 *
 * Validation is shown on the fields: a field's message appears once it has
 * been left (blur/change) or after a submit attempt, never on a pristine
 * form. Save stays enabled; a click with errors marks every field, focuses
 * the first one that failed and sends nothing. A 422/409 from the server
 * that names a `field` is shown on that field the same way, until its value
 * changes.
 *
 * Repository URL comes first: typing or pasting an address fills Provider
 * (known hosts only) and Repository, read with `parseRepoAddress` (the
 * browser half of specivo/hooks/repo_url.py). A field is filled only while
 * the person has not changed it by hand, or while it still holds the last
 * value filled in. A note says what was filled, with Undo. Leaving the field
 * (or pasting) rewrites a known host's or an SSH address as the repository's
 * web URL.
 *
 * "Environment types" is an editable list of rows, environment name (or a
 * prefix ending in `*`) and type, saved as `settings.environment_types`. A
 * row is checked as the server checks it: a name of 1 to 255 characters, not
 * `*` alone, not listed twice (any case), with a type; at most 100 rows.
 * Rows left completely empty are dropped on save. A row's errors show on its
 * fields like the other fields' errors (`aria-invalid`, `.form-error`).
 *
 * Editing may change the provider. The server then gives the integration a
 * new hook URL and secret, revealed once like on create, with a note that the
 * webhook must be set up again on the new forge.
 */
import { isOtherRepository, isSshAddress, keepUntouched, parseRepoAddress } from '../lib/repo-url.js';

// Read by tests/e2e/test_repository_url_autofill.py, which runs the shared case
// table (tests/fixtures/repo_urls.json) against the parser the browser uses.
window.spParseRepoAddress = parseRepoAddress;

export function projectRepositories(initial) {
    var i18n = Object.assign({
        saveFailed: 'Failed to save the repository.',
        connectFailed: 'Unable to connect.',
        loadFailed: 'Could not load deliveries.',
        newRepository: 'Connect a repository',
        editRepository: 'Edit repository',
        createRepository: 'Connect repository',
        saveChanges: 'Save changes',
        copy: 'Copy',
        copied: 'Copied',
        neverReceived: 'Never received',
        statusAccepted: 'Accepted',
        statusDuplicate: 'Duplicate',
        statusIgnored: 'Ignored',
        statusProcessed: 'Processed',
        statusFailed: 'Failed',
        errRepoName: 'Enter the repository as owner/name.',
        errRepoUrl: "Enter the repository's http(s) address.",
        errMergeStatus: 'Choose a merge status, or turn merge automation off.',
        detected: 'Detected {provider} repository {repo}',
        filledRepo: 'Filled in repository {repo} from the URL',
        providerChanging: 'Changing the provider gives this repository a new webhook URL and secret. The current webhook stops working at once; set it up again on {provider}.',
        providerChanged: 'The provider changed from {old} to {new}. The old webhook URL no longer works: set the webhook up again on {new} with this URL and secret.',
        renamed: '{provider} reports that this repository is now called {name}. Until you use the new name, issues transferred into it are not followed.',
        renameDone: 'The repository is now connected as {name}.',
        otherRepository: 'This connects another repository. Issues mirrored from {old} stay here, but later changes there are no longer followed.',
        otherThanReported: 'If the repository was only renamed, use the name {provider} reports: {name}.',
        errEnvName: 'Enter an environment name, or a prefix ending in *.',
        errEnvStar: 'A prefix needs at least one character before the *.',
        errEnvLong: 'Use at most 255 characters.',
        errEnvDuplicate: 'This environment is listed twice.',
        errEnvType: 'Choose a type.',
        errEnvTooMany: 'At most 100 environments can be listed.'
    }, initial.i18n || {});
    var ENV_MAX = 100;
    var envRowSeq = 0;

    function envRow(name, type) {
        envRowSeq += 1;
        return {key: envRowSeq, name: name || '', type: type || ''};
    }

    function envRowBlank(row) {
        return row.name.trim() === '' && row.type === '';
    }
    var PAGE = 20;
    var defaultRoleId = initial.defaultRoleId || null;

    function blankForm(provider) {
        return {
            provider: provider,
            repo_full_name: '',
            repo_url: '',
            scope: 'project',
            commands_enabled: false,
            time_logging_enabled: false,
            fixing_status_id: '',
            merge_automation_enabled: false,
            merge_status_id: '',
            ignore_external_pull_requests: true,
            environment_types: [],
            automation_role_id: defaultRoleId === null ? '' : String(defaultRoleId)
        };
    }

    // Mirrors the server's checks in specivo/schemas/repository.py.
    var REPO_NAME = /^[A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.-]+)+$/;
    var REPO_URL = /^https?:\/\/[^\s/?#]+/i;

    // Fields in the order they appear in the form; the first failed one gets focus.
    var FIELDS = [
        {name: 'repo_url', id: 'repository-url'},
        {name: 'provider', id: 'repository-provider'},
        {name: 'repo_full_name', id: 'repository-name'},
        {name: 'merge_status_id', id: 'repository-merge-status'},
        {name: 'environment_types', id: 'repository-env-list'}
    ];
    // Server error `field` values and the form field they belong to.
    var SERVER_FIELDS = {
        provider: 'provider',
        repo_full_name: 'repo_full_name',
        repo_url: 'repo_url',
        'settings.merge_status_id': 'merge_status_id',
        'settings.environment_types': 'environment_types'
    };

    function validName(value) {
        var v = value.trim().replace(/^\/+|\/+$/g, '');
        return REPO_NAME.test(v) && v.split('/').every(function (p) { return p !== '.' && p !== '..'; });
    }

    function idOrNull(value) {
        return value === '' || value === null || value === undefined ? null : parseInt(value, 10);
    }

    return {
        i18n: i18n,
        repositories: initial.repositories || [],
        providers: initial.providers || [],
        providerLabels: initial.providerLabels || {},
        projectKey: initial.projectKey || '',
        // Option values are strings, as <select> gives them back.
        statuses: (initial.statuses || []).map(function (st) { return {id: st.id, value: String(st.id), name: st.name}; }),
        roles: (initial.roles || []).map(function (r) { return {id: r.id, value: String(r.id), name: r.name}; }),
        canPickRole: initial.canPickRole === true,
        showModal: false,
        showDeleteModal: false,
        editing: null,
        deleting: null,
        saving: false,
        busy: false,
        error: '',
        notice: '',
        form: blankForm('github'),
        // Fields the person has left, a submit attempt, and the server's field errors.
        touched: {},
        submitted: false,
        serverErrors: {},
        // The save was refused, because someone saved something else since the dialog was opened.
        conflict: false,
        // Said to screen readers after the saved settings were loaded into the dialog.
        dialogNews: '',
        // The repository whose Mirror issues panel is open (project-issue-mirror.js), or null.
        mirrorId: null,
        mirrorProviders: initial.mirrorProviders || [],
        // URL auto-fill: the last values filled in, fields changed by hand, and the note with Undo.
        autoFilled: {provider: null, repo_full_name: null},
        manual: {provider: false, repo_full_name: false},
        fillNote: null,
        _pasted: false,
        reveal: null,
        copied: '',
        log: null,
        deliveries: [],
        total: 0,
        offset: 0,
        loadingLog: false,
        logError: '',

        /** What is wrong with the form now, field by field, whether shown yet or not. */
        get clientErrors() {
            var f = this.form;
            var errors = {};
            if (!validName(f.repo_full_name)) errors.repo_full_name = i18n.errRepoName;
            if (!REPO_URL.test(f.repo_url.trim())) errors.repo_url = i18n.errRepoUrl;
            if (f.merge_automation_enabled && f.merge_status_id === '') errors.merge_status_id = i18n.errMergeStatus;
            if (Object.keys(this.envErrors).length > 0) errors.environment_types = i18n.errEnvName;
            return errors;
        },

        /** Errors of the environment rows: {"<key>.name" | "<key>.type" | "list": message}. */
        get envErrors() {
            var errors = {};
            var seen = {};
            var rows = this.form.environment_types.filter(function (r) { return !envRowBlank(r); });
            if (rows.length > ENV_MAX) errors.list = i18n.errEnvTooMany;
            rows.forEach(function (row) {
                var name = row.name.trim();
                if (name === '') {
                    errors[row.key + '.name'] = i18n.errEnvName;
                } else if (name === '*') {
                    errors[row.key + '.name'] = i18n.errEnvStar;
                } else if (name.length > 255) {
                    errors[row.key + '.name'] = i18n.errEnvLong;
                } else if (seen[name.toLowerCase()]) {
                    errors[row.key + '.name'] = i18n.errEnvDuplicate;
                } else {
                    seen[name.toLowerCase()] = true;
                }
                if (row.type === '') errors[row.key + '.type'] = i18n.errEnvType;
            });
            return errors;
        },

        /** The message under an environment row's *part* ("name" or "type"), once shown. */
        envErrorFor(row, part) {
            var message = this.envErrors[row.key + '.' + part];
            if (message && (this.touched['env.' + row.key + '.' + part] || this.submitted)) return message;
            return '';
        },

        envInvalid(row, part) {
            return this.envErrorFor(row, part) ? 'true' : null;
        },

        envDescribedBy(row, part) {
            return this.envErrorFor(row, part) ? 'repository-env-' + row.key + '-' + part + '-error' : null;
        },

        /** The message for the whole list: too many rows, or the server's error about it. */
        envListError() {
            if (this.envErrors.list && this.submitted) return this.envErrors.list;
            var server = this.serverErrors.environment_types;
            if (server && JSON.stringify(this._envPayload()) === server.value) return server.message;
            return '';
        },

        touchEnv(row, part) {
            this.touched['env.' + row.key + '.' + part] = true;
        },

        addEnvRow() {
            this.form.environment_types.push(envRow('', ''));
            var key = envRowSeq;
            this.$nextTick(function () {
                var el = document.getElementById('repository-env-' + key + '-name');
                if (el) el.focus();
            });
        },

        removeEnvRow(row) {
            this.form.environment_types = this.form.environment_types.filter(function (r) { return r.key !== row.key; });
        },

        _envPayload() {
            var out = {};
            this.form.environment_types.forEach(function (row) {
                if (envRowBlank(row)) return;
                out[row.name.trim()] = row.type;
            });
            return out;
        },

        /** The message shown under *field*, or '' while it is valid or still pristine. */
        errorFor(field) {
            var message = this.clientErrors[field];
            if (message && (this.touched[field] || this.submitted)) return message;
            var server = this.serverErrors[field];
            // A server error stands until the value it was about changes.
            if (server && this._fieldValue(field) === server.value) return server.message;
            return '';
        },

        /** `aria-invalid` for *field*: "true" while its error shows, else no attribute. */
        invalid(field) {
            return this.errorFor(field) ? 'true' : null;
        },

        /** `aria-describedby` for *field*: its hint (if any) and its message while one shows. */
        describedBy(field, hintId) {
            var ids = hintId ? [hintId] : [];
            if (this.errorFor(field)) ids.push(this.fieldId(field) + '-error');
            return ids.length ? ids.join(' ') : null;
        },

        _fieldValue(field) {
            return field === 'environment_types' ? JSON.stringify(this._envPayload()) : String(this.form[field]);
        },

        fieldId(field) {
            var found = FIELDS.find(function (x) { return x.name === field; });
            return found ? found.id : field;
        },

        touch(field) {
            this.touched[field] = true;
        },

        _resetValidation() {
            this.touched = {};
            this.submitted = false;
            this.serverErrors = {};
            this.conflict = false;
            this.dialogNews = '';
            this.autoFilled = {provider: null, repo_full_name: null};
            this.manual = {provider: false, repo_full_name: false};
            this.fillNote = null;
        },

        /** Whether auto-fill may set *field*: not changed by hand, or still what was filled in last. */
        _mayFill(field) {
            if (!this.manual[field]) return true;
            return this.autoFilled[field] !== null && this.form[field] === this.autoFilled[field];
        },

        /** Fill Provider and Repository from the URL, where allowed; note what changed. */
        _autoFill() {
            var found = parseRepoAddress(this.form.repo_url, this.form.provider);
            if (!found) return;
            var before = {provider: this.form.provider, repo_full_name: this.form.repo_full_name};
            var changed = false;
            if (found.knownHost && found.provider !== this.form.provider && this.providers.indexOf(found.provider) !== -1 && this._mayFill('provider')) {
                this.form.provider = found.provider;
                this.autoFilled.provider = found.provider;
                changed = true;
            }
            if (found.repoFullName !== this.form.repo_full_name && this._mayFill('repo_full_name')) {
                this.form.repo_full_name = found.repoFullName;
                this.autoFilled.repo_full_name = found.repoFullName;
                changed = true;
            }
            if (!changed) return;
            var text = found.knownHost
                ? i18n.detected.replace('{provider}', this.providerLabel(this.form.provider))
                : i18n.filledRepo;
            this.fillNote = {
                text: text.replace('{repo}', this.form.repo_full_name),
                // Undo goes back to before the first fill of a run (typing fills on every key).
                previous: this.fillNote ? this.fillNote.previous : before
            };
        },

        onUrlInput() {
            // The input event of a paste: the pasted text is in the model now.
            if (this._pasted) {
                this._pasted = false;
                this.onUrlCommit();
                return;
            }
            this._autoFill();
        },

        /** On leaving the field or a paste: a known host's or an SSH address becomes the web URL of the repository. */
        onUrlCommit() {
            var raw = this.form.repo_url;
            var found = parseRepoAddress(raw, this.form.provider);
            if (found && (found.knownHost || isSshAddress(raw)) && found.url !== raw) this.form.repo_url = found.url;
            this._autoFill();
        },

        onUrlPaste() {
            this._pasted = true;
        },

        /** A change by hand: auto-fill leaves the field alone from now on, and the note goes. */
        onManualChange(field) {
            this.manual[field] = true;
            this.fillNote = null;
            if (field === 'provider') this._autoFill();
        },

        undoFill() {
            if (!this.fillNote) return;
            this.form.provider = this.fillNote.previous.provider;
            this.form.repo_full_name = this.fillNote.previous.repo_full_name;
            this.manual = {provider: true, repo_full_name: true};
            this.autoFilled = {provider: null, repo_full_name: null};
            this.fillNote = null;
        },

        /** Editing, with another provider picked than the integration has. */
        get providerChanging() {
            return this.editing !== null && this.form.provider !== this.editing.provider;
        },

        providerChangingText() {
            return i18n.providerChanging.replace('{provider}', this.providerLabel(this.form.provider));
        },

        providerChangedText() {
            if (!this.reveal || !this.reveal.previousProvider) return '';
            var labelNew = this.providerLabel(this.reveal.provider);
            return i18n.providerChanged
                .replace('{old}', this.providerLabel(this.reveal.previousProvider))
                .split('{new}').join(labelNew);
        },

        /** While editing: a warning when the address typed is another repository's and issues are mirrored from this one. */
        otherRepositoryText() {
            var old = this.editing;
            if (!old || !old.settings || !old.settings.issue_mirror || !isOtherRepository(old, this.form)) return '';
            var text = i18n.otherRepository.replace('{old}', old.repo_full_name);
            if (!old.reported_repo_name) return text;
            return text + ' ' + i18n.otherThanReported
                .replace('{provider}', this.providerLabel(old.provider)).replace('{name}', old.reported_repo_name);
        },

        renameText(r) {
            return i18n.renamed.replace('{provider}', this.providerLabel(r.provider)).replace('{name}', r.reported_repo_name);
        },

        /** Connect the repository under the name its forge reported. */
        async confirmRename(r) {
            if (this.busy) return;
            var name = r.reported_repo_name;
            await this._action(this.base() + r.id + '/', 'PATCH', {confirm_reported_name: name});
            if (this.notice) return;
            this.notice = i18n.renameDone.replace('{name}', name);
            this._focusLater('sp-mirror-toggle-' + r.id);
        },

        /** Move to the first field showing an error: scroll it into view and focus it. */
        _focusFirstError() {
            var self = this;
            this.$nextTick(function () {
                var first = FIELDS.find(function (x) { return self.errorFor(x.name); });
                var el = first ? document.getElementById(first.id) : null;
                // The environment list: its first field with an error, else the list itself.
                if (el && first.name === 'environment_types') el = el.querySelector('[aria-invalid="true"]') || el;
                if (!el) return;
                el.scrollIntoView({block: 'center'});
                el.focus({preventScroll: true});
            });
        },

        /** Put the field errors of a 422/409 body on their fields; true when at least one landed. */
        _serverFieldErrors(body) {
            var found = false;
            var self = this;
            (body.errors || []).forEach(function (err) {
                // An error about one entry (settings.environment_types.<name>) belongs to the list.
                var name = err.field && err.field.indexOf('settings.environment_types.') === 0 ? 'settings.environment_types' : err.field;
                var field = SERVER_FIELDS[name];
                if (!field || !err.message) return;
                self.serverErrors[field] = {
                    message: String(err.message).replace(/^Value error, /, ''),
                    value: self._fieldValue(field)
                };
                found = true;
            });
            return found;
        },

        statusName(id) {
            var found = this.statuses.find(function (s) { return s.id === id; });
            return found ? found.name : '';
        },

        roleName(id) {
            var found = this.roles.find(function (r) { return r.id === id; });
            return found ? found.name : '';
        },

        onCommandsChange() {
            if (!this.form.commands_enabled) this.form.time_logging_enabled = false;
        },

        base() {
            return spUrl('/api/v1/projects/' + this.projectKey + '/repositories/');
        },

        providerLabel(name) {
            return this.providerLabels[name] || name;
        },

        formatTime(iso) {
            return spFormatDate(iso, {month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit'});
        },

        lastDelivery(r) {
            return r.last_delivery_at ? this.formatTime(r.last_delivery_at) : i18n.neverReceived;
        },

        statusLabel(s) {
            return {
                accepted: i18n.statusAccepted,
                duplicate: i18n.statusDuplicate,
                ignored: i18n.statusIgnored,
                processed: i18n.statusProcessed,
                failed: i18n.statusFailed
            }[s] || s;
        },

        statusClass(s) {
            return 'sp-repo-status sp-repo-status-' + s;
        },

        async _error(res, fallback) {
            var err = await res.json().catch(function () { return {}; });
            return (err.errors && err.errors[0] && err.errors[0].message) || fallback;
        },

        async _send(url, method, payload) {
            return spFetch(url, {
                method: method,
                headers: {'Content-Type': 'application/json'},
                body: payload === undefined ? undefined : JSON.stringify(payload)
            });
        },

        openCreate() {
            this.editing = null;
            this.error = '';
            this._resetValidation();
            this.form = blankForm(this.providers[0] || 'github');
            this.showModal = true;
        },

        openEdit(r) {
            this.editing = r;
            this.error = '';
            this._resetValidation();
            var settings = r.settings || {};
            var form = blankForm(r.provider);
            form.repo_full_name = r.repo_full_name;
            form.repo_url = r.repo_url;
            form.scope = r.scope;
            form.commands_enabled = settings.commands_enabled === true;
            form.time_logging_enabled = settings.time_logging_enabled === true;
            form.fixing_status_id = settings.fixing_status_id ? String(settings.fixing_status_id) : '';
            form.merge_automation_enabled = settings.merge_automation_enabled === true;
            form.merge_status_id = settings.merge_status_id ? String(settings.merge_status_id) : '';
            form.ignore_external_pull_requests = settings.ignore_external_pull_requests !== false;
            var envTypes = settings.environment_types || {};
            form.environment_types = Object.keys(envTypes).map(function (name) { return envRow(name, envTypes[name]); });
            if (r.automation_role_id) form.automation_role_id = String(r.automation_role_id);
            this.form = form;
            this.showModal = true;
        },

        _store(saved, previousProvider) {
            var secret = saved.secret;
            delete saved.secret;
            var idx = this.repositories.findIndex(function (r) { return r.id === saved.id; });
            if (idx === -1) {
                this.repositories.unshift(saved);
            } else {
                this.repositories[idx] = saved;
            }
            // $git holds one role per project: every integration shows it.
            this.repositories.forEach(function (r) {
                if (r.settings && r.settings.merge_automation_enabled) r.automation_role_id = saved.automation_role_id;
            });
            if (this.log && this.log.id === saved.id) this.log = saved;
            if (secret) {
                this.reveal = {
                    provider: saved.provider,
                    previousProvider: previousProvider && previousProvider !== saved.provider ? previousProvider : null,
                    repo: saved.repo_full_name,
                    hook_url: saved.hook_url,
                    secret: secret
                };
                this.copied = '';
            }
        },

        /* The create or update request body from the form. */
        _payload() {
            var f = this.form;
            var payload = {
                repo_full_name: f.repo_full_name.trim(),
                repo_url: f.repo_url.trim(),
                scope: f.scope,
                settings: {
                    commands_enabled: f.commands_enabled,
                    time_logging_enabled: f.commands_enabled && f.time_logging_enabled,
                    fixing_status_id: idOrNull(f.fixing_status_id),
                    merge_automation_enabled: f.merge_automation_enabled,
                    merge_status_id: idOrNull(f.merge_status_id),
                    ignore_external_pull_requests: f.ignore_external_pull_requests,
                    environment_types: this._envPayload()
                }
            };
            // Only a role picked here is sent: the version below does not cover it.
            var role = idOrNull(f.automation_role_id);
            var held = this.editing ? this.editing.automation_role_id : null;
            if (f.merge_automation_enabled && this.canPickRole && role !== null && role !== held) payload.automation_role_id = role;
            payload.provider = f.provider;
            // Refused (409) when someone saved something else since the dialog was opened.
            if (this.editing) payload.settings_version = this.editing.settings_version;
            return payload;
        },

        async save() {
            if (this.saving) return;
            this.submitted = true;
            this.serverErrors = {};
            if (Object.keys(this.clientErrors).length > 0) {
                this._focusFirstError();
                return;
            }
            this.saving = true;
            this.error = '';
            var payload = this._payload();
            var url = this.editing ? this.base() + this.editing.id + '/' : this.base();
            var previousProvider = this.editing ? this.editing.provider : null;
            try {
                var res = await this._send(url, this.editing ? 'PATCH' : 'POST', payload);
                if (res.ok) {
                    this._store(await res.json(), previousProvider);
                    this.showModal = false;
                } else {
                    var body = await res.json().catch(function () { return {}; });
                    if (body.errors && body.errors[0] && body.errors[0].code === 'repository_settings_changed') {
                        this._dialogConflict();
                    } else if (this._serverFieldErrors(body)) {
                        this._focusFirstError();
                    } else {
                        this.error = (body.errors && body.errors[0] && body.errors[0].message) || i18n.saveFailed;
                    }
                }
            } catch (_e) {
                this.error = i18n.connectFailed;
            }
            this.saving = false;
        },

        _dialogConflict() {
            this.conflict = true;
            this._focusLater('repository-conflict');
        },

        /** After a conflict: go on from the saved settings, or (*mine*) save the form in their place. */
        async resolveConflict(mine) {
            if (this.saving) return;
            this.saving = true;
            this.error = '';
            var before = this.editing, row = null;
            try {
                var res = await spFetch(this.base() + this.editing.id + '/');
                if (res.ok) row = await res.json();
                else this.error = await this._error(res, i18n.saveFailed);
            } catch (_e) {
                this.error = i18n.connectFailed;
            }
            this.saving = false;
            // Closed or opened anew meanwhile (which clears the conflict): the answer is for nobody.
            if (!row || !this.showModal || !this.conflict) return;
            this._store(row);
            if (!mine) {
                this.openEdit(row);
                this.dialogNews = i18n.loadedSaved;
                this._focusLater('repository-url');
                return;
            }
            this.form = keepUntouched(this.form, before, row);
            this.editing = row;
            this.conflict = false;
            // The address typed here is another repository than the one saved meanwhile: the warning says so first.
            if (this.otherRepositoryText()) {
                this._focusLater('repository-name');
                return;
            }
            await this.save();
            if (this.showModal && this.error) this._focusLater('repository-save');
        },

        _focusLater(id) {
            this.$nextTick(function () {
                var el = document.getElementById(id);
                if (el) el.focus();
            });
        },

        async _action(url, method, payload) {
            this.busy = true;
            this.notice = '';
            try {
                var res = await this._send(url, method, payload);
                if (res.ok) {
                    this._store(await res.json());
                } else {
                    this.notice = await this._error(res, i18n.saveFailed);
                }
            } catch (_e) {
                this.notice = i18n.connectFailed;
            }
            this.busy = false;
        },

        toggle(r) {
            return this._action(this.base() + r.id + '/', 'PATCH', {is_active: !r.is_active});
        },

        rotate(r) {
            return this._action(this.base() + r.id + '/rotate-secret/', 'POST');
        },

        copy(field) {
            if (!this.reveal) return;
            navigator.clipboard.writeText(this.reveal[field]);
            this.copied = field;
            var self = this;
            setTimeout(function () { if (self.copied === field) self.copied = ''; }, 2000);
        },

        confirmDelete(r) {
            this.deleting = r;
            this.showDeleteModal = true;
        },

        async doDelete() {
            if (!this.deleting) return;
            var target = this.deleting;
            this.busy = true;
            try {
                var res = await spFetch(this.base() + target.id + '/', {method: 'DELETE'});
                if (res.ok || res.status === 204) {
                    this.repositories = this.repositories.filter(function (r) { return r.id !== target.id; });
                    if (this.log && this.log.id === target.id) this.log = null;
                    if (this.reveal && this.reveal.hook_url === target.hook_url) this.reveal = null;
                    this.showDeleteModal = false;
                    this.deleting = null;
                }
            } catch (_e) {}
            this.busy = false;
        },

        mirrorSupported(r) {
            return this.mirrorProviders.indexOf(r.provider) !== -1;
        },

        toggleMirror(r) {
            this.mirrorId = this.mirrorId === r.id ? null : r.id;
        },

        /* Close the Mirror issues panel and give the focus back to the button that opened it. */
        closeMirror(r) {
            this.mirrorId = null;
            this.$nextTick(function () {
                var btn = document.getElementById('sp-mirror-toggle-' + r.id);
                if (btn) btn.focus();
            });
        },

        async openLog(r) {
            if (this.log && this.log.id === r.id) {
                this.log = null;
                return;
            }
            this.log = r;
            await this.loadLog(0);
        },

        async loadLog(offset) {
            if (!this.log) return;
            this.loadingLog = true;
            this.logError = '';
            try {
                var res = await spFetch(this.base() + this.log.id + '/deliveries/?limit=' + PAGE + '&offset=' + offset);
                if (res.ok) {
                    var page = await res.json();
                    this.deliveries = page.items;
                    this.total = page.total_count;
                    this.offset = page.offset;
                } else {
                    this.logError = await this._error(res, i18n.loadFailed);
                }
            } catch (_e) {
                this.logError = i18n.connectFailed;
            }
            this.loadingLog = false;
        },

        get hasNewer() {
            return this.offset > 0;
        },

        get hasOlder() {
            return this.offset + PAGE < this.total;
        },

        newer() {
            return this.loadLog(Math.max(0, this.offset - PAGE));
        },

        older() {
            return this.loadLog(this.offset + PAGE);
        }
    };
}
