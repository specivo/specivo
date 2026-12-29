import { avatarIconClass, avatarInitials } from '../lib/avatar';

/* One searchable filter field of the issue list filter bar (assignee, tag,
   release). An ARIA 1.2 combobox: a text input that owns a listbox of
   suggestions fetched page by page from a search endpoint while the user
   types. Picking a suggestion writes its value into the field's hidden input
   and submits the filter form, so the choice lives in the URL; the chosen
   value is then rendered by the server as a chip with a plain clear link.

   Config (from the template):
     endpoint   search URL; receives q, offset and limit, answers a JSON list
     kind       'user' | 'tag' | 'version' | 'model' | 'project' | 'event' — how
                a row is shaped and drawn ('event': an audit event type from
                [{value, category}], the category beside it)
     listId     id of the listbox element (option ids derive from it)
     specials   fixed options listed first, e.g. Unassigned / Me / No release:
                [{value, label, user?}]
     projectKey the current project, to mark versions shared from elsewhere
     pageSize   rows per request (default 20)
     maxItems   show at most this many suggestions and load no more on scroll
                (default 0: no cap, pages load as the list scrolls); when more
                match, a hint says to type to narrow them
     freeText   true for a plain form field rather than a filter: the text
                input itself carries the form value (so typing a value works
                without JS), and picking a suggestion fills it in instead of
                submitting the form. Used by the issue picker.
     value      the text field's starting text (freeText: the field's current value)
     minChars   ask the endpoint only once this many letters are typed (default 0),
                for endpoints that refuse a shorter query
     scopeField name of another field of the same form whose value is sent as
                `project`, so the suggestions follow e.g. a project select.
     scopeParam the query parameter the scopeField value is sent as (default
                `project`), e.g. `category` for the audit event type filter
     valueKey   for kind 'user': the user field submitted as the value (default
                `id`), e.g. `login` for a filter that keeps logins in the URL
     groups     for kind 'person': the name of each suggestion group, shown beside
                the person ({participant, member, guest, new})
     pickEvent  for a field that adds to a list kept by an enclosing component
                (e.g. "Add project"): picking a suggestion dispatches this
                event with {value, label, secondary}, clears the text and never
                submits the form.

   Kind 'person' rows come from a people search answering [{value, label,
   group}] (the meeting speaker screen): the value is a token such as `u:12`.

   Kind 'issue' rows come from an issue search answering
   [{key, subject, project_key, status}]: the key is the value.

   Kind 'choice' rows come from an endpoint that words its rows itself
   ([{id, name, note}], the meeting form's versions and sprints): the id is
   the value, the note is shown beside the name.

   Kind 'decision' rows come from a project's decision list ({items: [{number,
   title, status}]}): the number is the value. */
/* A count from the template's config: 0 when absent or not a number. */
function countOf(value) {
    return Number(value) || 0;
}

export function filterCombobox(config) {
    var cfg = config || {};
    return {
        endpoint: cfg.endpoint || '',
        kind: cfg.kind || 'tag',
        listId: cfg.listId || 'sp-filter-combo-list',
        specials: cfg.specials || [],
        projectKey: cfg.projectKey || '',
        pageSize: cfg.pageSize || 20,
        maxItems: countOf(cfg.maxItems),
        freeText: !!cfg.freeText,
        minChars: countOf(cfg.minChars),
        scopeField: cfg.scopeField || '',
        scopeParam: cfg.scopeParam || 'project',
        valueKey: cfg.valueKey || 'id',
        pickEvent: cfg.pickEvent || '',
        groups: cfg.groups || {},

        // A free-text field starts with the value the server rendered into it.
        // A filter field can also start with text (what was typed and matched nothing).
        query: cfg.value ? String(cfg.value) : '',
        items: [],
        open: false,
        loading: false,
        // Whether the endpoint has answered what the field holds now.
        answered: false,
        hasMore: false,
        // maxItems: more suggestions match than are shown.
        narrowHint: false,
        offset: 0,
        activeIndex: -1,
        debounceTimer: null,
        requestSeq: 0,
        _lastQuery: null,
        _picked: false,
        _quiet: false,

        init() {
            var self = this;
            this.$watch('query', function () {
                // Filling in a picked value is not a new search.
                if (self._picked) { self._picked = false; return; }
                self.open = true;
                self.search();
            });
            var reposition = function () { if (self.open) self._place(); };
            this.$watch('open', function (isOpen) { if (isOpen) self.$nextTick(reposition); });
            this.$watch('items', function () { self.$nextTick(reposition); });
            this.$watch('loading', function () { self.$nextTick(reposition); });
            window.addEventListener('scroll', reposition, true);
            window.addEventListener('resize', reposition);
        },

        /* Anchor the menu under the field (spAnchorMenu), then keep it inside
           the viewport: on a phone the menu is wider than a field near the
           right edge. */
        _place() {
            var menu = this.$el.querySelector('.sp-ac-menu');
            if (!menu) return;
            spAnchorMenu(this.$el, menu);
            var margin = 8;
            var rect = menu.getBoundingClientRect();
            var maxRight = document.documentElement.clientWidth - margin;
            if (rect.right > maxRight) {
                menu.style.left = Math.max(margin, maxRight - rect.width) + 'px';
            }
        },

        /* ---- ARIA helpers ---- */

        optionId(idx) {
            return this.listId + '-opt-' + idx;
        },

        activeId() {
            return this.open && this.activeIndex >= 0 && this.activeIndex < this.items.length
                ? this.optionId(this.activeIndex)
                : '';
        },

        expanded() {
            return this.showing() ? 'true' : 'false';
        },

        /* "No matches" is an answer to what was typed: not before, nor while it is being looked up. */
        noMatches() {
            return this.answered && !this.loading && this.items.length === 0 && this.query.trim() !== '';
        },

        /* Whether the list is on the screen: open, with something to say. */
        showing() {
            return this.open && (this.loading || this.items.length > 0 || this.noMatches());
        },

        isActive(idx) {
            return idx === this.activeIndex ? 'true' : 'false';
        },

        /* ---- Rows ---- */

        _userRow(u, value, label) {
            var name = label || u.display_name || u.login;
            var color = u.avatar_color || '';
            return {
                key: 'v-' + value,
                value: String(value),
                label: name,
                secondary: label ? '' : (u.display_name && u.display_name !== u.login ? u.login : ''),
                isUser: true,
                avatarIcon: avatarIconClass(u.login),
                avatarUrl: avatarIconClass(u.login) ? '' : (u.avatar_url || ''),
                initials: avatarInitials(u.display_name || u.login),
                avatarStyle: color ? 'background:' + color + ';color:white' : '',
                color: '',
                special: false
            };
        },

        /* A row whose value is a text key: project (the key, named by the
           project), issue (the key, its subject beside it) or audit event
           type (the type, its category beside it). */
        _keyedRow(value, label, secondary) {
            return {
                key: 'v-' + value,
                value: String(value),
                label: label,
                secondary: secondary || '',
                isUser: false,
                color: '',
                special: false
            };
        },

        /* The row of a kind whose value is a text key (see _keyedRow); null for the other kinds. */
        _keyedKindRow(item) {
            switch (this.kind) {
            // GET /api/v1/projects/?q=: the key is the value, the name the label.
            case 'project': return this._keyedRow(item.key, item.name, item.key);
            case 'issue': return this._keyedRow(item.key, item.key, item.subject);
            case 'event': return this._keyedRow(item.value, item.value, item.category);
            case 'person': return this._keyedRow(item.value, item.label, this.groups[item.group] || '');
            // GET /api/v1/projects/{key}/decisions/?q=: the number is the value, "#12 title" the label.
            case 'decision': return this._keyedRow(item.number, '#' + item.number + ' ' + item.title, item.status);
            // A row the server words itself ({id, name, note}): the meeting form's versions and sprints.
            case 'choice': return this._keyedRow(item.id, item.name, item.note);
            default: return null;
            }
        },

        _row(item) {
            if (this.kind === 'user') return this._userRow(item, item[this.valueKey], '');
            var keyed = this._keyedKindRow(item);
            if (keyed) return keyed;
            var row = {
                key: 'v-' + item.id,
                value: String(item.id),
                label: item.name,
                secondary: '',
                isUser: false,
                color: this.kind === 'tag' && item.color ? 'background:' + item.color : '',
                special: false
            };
            if (this.kind === 'model') {
                // The provider and a few of the other names the price list knows the model by.
                var names = (item.aliases || []).slice(0, 3);
                if (item.provider) names.unshift(item.provider);
                row.secondary = names.join(' · ');
            }
            if (this.kind === 'version') {
                var notes = [];
                if (item.project_key && item.project_key !== this.projectKey) notes.push(item.project_key);
                if (item.status && item.status !== 'open') notes.push(item.status);
                row.secondary = notes.join(' · ');
            }
            return row;
        },

        _specialRows(q) {
            var lower = (q || '').toLowerCase();
            var rows = [];
            var self = this;
            this.specials.forEach(function (s) {
                if (lower && String(s.label).toLowerCase().indexOf(lower) === -1) return;
                var row;
                if (s.user) {
                    row = self._userRow(s.user, s.value, s.label);
                } else {
                    row = { value: s.value, label: s.label, secondary: '', isUser: false, color: '' };
                }
                row.key = 's-' + s.value;
                row.special = true;
                rows.push(row);
            });
            return rows;
        },

        /* ---- Fetching ---- */

        _scope() {
            if (!this.scopeField) return '';
            var form = this.$el.closest('form');
            var field = form && form.elements[this.scopeField];
            return field && field.value ? String(field.value) : '';
        },

        _url(q, offset) {
            var sep = this.endpoint.indexOf('?') === -1 ? '?' : '&';
            // A capped list asks for one row more than it shows, to know whether more match.
            var limit = this.maxItems ? this.maxItems + 1 : this.pageSize;
            var url = this.endpoint + sep + 'limit=' + limit + '&offset=' + offset;
            if (q) url += '&q=' + encodeURIComponent(q);
            var scope = this._scope();
            if (scope) url += '&' + this.scopeParam + '=' + encodeURIComponent(scope);
            return url;
        },

        async fetchPage(append) {
            var q = (this.query || '').trim();
            var offset = append ? this.offset : 0;
            var seq = ++this.requestSeq;
            this.loading = true;
            try {
                var res = await spFetch(this._url(q, offset));
                if (seq !== this.requestSeq) return;
                if (res.ok) {
                    var data = await res.json();
                    if (seq !== this.requestSeq) return;
                    var list = Array.isArray(data) ? data : (data.items || []);
                    var rows = list.map(this._row.bind(this));
                    if (append) {
                        this.items = this.items.concat(rows);
                    } else {
                        this.items = this._capped(this._specialRows(q).concat(rows));
                        this.activeIndex = this.items.length ? 0 : -1;
                    }
                    this.offset = offset + list.length;
                    // A capped list never loads more; the user types to narrow it.
                    this.hasMore = !this.maxItems && list.length >= this.pageSize;
                } else if (!append) {
                    this.items = this._capped(this._specialRows(q));
                    this.hasMore = false;
                }
            } catch (_e) {
                if (!append) this.items = this._capped(this._specialRows(q));
                this.hasMore = false;
            }
            if (seq === this.requestSeq) {
                this.loading = false;
                this.answered = true;
            }
        },

        /* The first maxItems rows (all without a cap); narrowHint tells whether more matched. */
        _capped(rows) {
            this.narrowHint = this.maxItems > 0 && rows.length > this.maxItems;
            return this.narrowHint ? rows.slice(0, this.maxItems) : rows;
        },

        search() {
            var q = (this.query || '').trim();
            // The scope is part of the key: another project, other suggestions.
            var key = q + '\u0000' + this._scope();
            if (key === this._lastQuery) return;
            this._lastQuery = key;
            clearTimeout(this.debounceTimer);
            this.answered = false;
            // An answer to the earlier text is not one to this.
            this.requestSeq++;
            if (q.length < this.minChars) {
                // An endpoint that needs a few letters (issues/autocomplete/) is not asked with fewer.
                this.items = [];
                this.narrowHint = false;
                this.hasMore = false;
                this.loading = false;
                return;
            }
            var self = this;
            this.debounceTimer = setTimeout(function () { self.fetchPage(false); }, q ? 200 : 0);
        },

        loadMore() {
            if (this.loading || !this.hasMore) return;
            this.fetchPage(true);
        },

        onScroll(event) {
            var el = event.target;
            if (el.scrollTop + el.clientHeight >= el.scrollHeight - 24) this.loadMore();
        },

        /* ---- Interaction ---- */

        onFocus() {
            // A focus moved here by the page (quietFocus) leaves the list closed.
            if (this._quiet) { this._quiet = false; return; }
            this.open = true;
            this.search();
        },

        /* Focus the field without opening the suggestions (after the page cleared a value). */
        quietFocus() {
            var field = this.$root.querySelector('input[role="combobox"]');
            if (!field || document.activeElement === field) return;
            this._quiet = true;
            field.focus();
            if (document.activeElement !== field) this._quiet = false;
        },

        onBlur() {
            var self = this;
            // Delay so a click on a row still lands.
            setTimeout(function () { self.close(); }, 150);
        },

        close() {
            this.open = false;
            this.activeIndex = -1;
        },

        _scrollActiveIntoView() {
            var self = this;
            this.$nextTick(function () {
                var el = document.getElementById(self.optionId(self.activeIndex));
                if (el && el.scrollIntoView) el.scrollIntoView({ block: 'nearest' });
            });
        },

        moveDown() {
            if (!this.open) {
                this.open = true;
                this.search();
                if (this.items.length) this.activeIndex = 0;
                return;
            }
            if (this.activeIndex < this.items.length - 1) {
                this.activeIndex++;
                this._scrollActiveIntoView();
            }
            if (this.activeIndex >= this.items.length - 2) this.loadMore();
        },

        moveUp() {
            if (this.activeIndex > 0) {
                this.activeIndex--;
                this._scrollActiveIntoView();
            }
        },

        onEnter(event) {
            // With the list open Enter picks; otherwise it submits the form as usual.
            if (!this.showing() && !this._coming()) return;
            var hasActive = this.activeIndex >= 0 && this.activeIndex < this.items.length;
            // A free-text field, or a filter whose text field is submitted too (text_name), lets
            // Enter submit what was typed when no suggestion is highlighted.
            var typedSubmits = this.$root.querySelector('input[role="combobox"][name]');
            if ((this.freeText || typedSubmits) && !hasActive) { this.close(); return; }
            event.preventDefault();
            if (hasActive) this.choose(this.items[this.activeIndex]);
        },

        /* Whether the list is about to open: what was typed is being looked up, or will be in a moment. */
        _coming() {
            var typed = this.query.trim().length;
            return this.open && !this.answered && typed > 0 && typed >= this.minChars;
        },

        /* One thing per press: the list (also one that is only coming), else the dialog the field is in, else the text. */
        onEscape(event) {
            var listed = this.showing() || this._coming();
            if (!listed && this.$root.closest('dialog, [role="dialog"]')) return;
            event.preventDefault();
            if (listed) {
                event.stopPropagation();
                this.close();
            } else {
                this.query = '';
            }
        },

        choose(item) {
            if (this.pickEvent) {
                this.$dispatch(this.pickEvent, { value: item.value, label: item.label, secondary: item.secondary });
                // Clearing the text is not a new search.
                this._picked = this.query !== '';
                this.query = '';
                this._lastQuery = null;
                this.close();
                return;
            }
            if (this.freeText) {
                this._picked = this.query !== item.value;
                this.query = item.value;
                this.close();
                return;
            }
            var input = this.$refs.value;
            if (!input) return;
            input.value = item.value;
            input.disabled = false;
            // A field that also takes typed text without JS (text_name) sends only the pick.
            var text = this.$root.querySelector('input[role="combobox"]');
            if (text) text.removeAttribute('name');
            this.close();
            var form = this.$el.closest('form');
            if (!form) return;
            // The form carries no offset, so the filtered list starts at page one.
            if (form.requestSubmit) form.requestSubmit(); else form.submit();
        }
    };
}
