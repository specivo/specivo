// The notifications page (/my/notifications/, pages/notifications.html).
//
// The server renders the first page with the filters from the URL, grouped
// by day, so the page works without JavaScript. This component adds:
//
// - item actions (mark read or unread, done, move to inbox, unwatch) through
//   the REST API, applied at once and rolled back if the request fails. An
//   item's state is its classes (sp-notif-unread, sp-notif-done): the item
//   macro renders the controls of every state and the CSS shows the right
//   ones, so nothing is rendered here;
// - bulk selection (the select-all module ticks the checkboxes of the form
//   #sp-notif-bulk) with a toolbar, and "Mark all read" for the current
//   filter;
// - "load more": the next page from /partials/notifications/list/ is
//   appended, and a day that continues from the previous page joins it;
// - live changes. On `notification.changed`, a resync and every poll it
//   fetches the first rows of the current view again and compares: rows that
//   are new go behind a pill ("3 new notifications, show") instead of
//   shifting the list; rows already shown are updated in place, except one
//   the pointer or the focus is on (it is updated once they leave); rows
//   gone from the view are dimmed, not removed. A remote change never moves
//   focus or scrolls (the rules for every live surface).
//
// Configured through data attributes (data-state, data-fragment-url,
// data-counts-url, data-filter, data-paged, data-announce, data-i18n) and
// driven by plain property and method names, so it works with the Alpine CSP
// build. The client holds no notification text: every sentence is rendered
// by the server, the few strings here come from data-i18n.

import { readI18n } from './header-timer';
import { pluralize } from './notification-bell';

export var CHECK_DEBOUNCE_MS = 300;
var NAVIGATE_WAIT_MS = 1500;
var CHECK_LIMIT_MIN = 25;
var CHECK_LIMIT_MAX = 100;

/**
 * The ids of fresh rows (newest first) that are new to the list: not shown
 * yet and newer than the last row both lists share. Rows after it are older
 * rows the list simply has not loaded; when the lists share nothing, every
 * fresh row is new.
 */
export function newRowIds(freshIds, shownIds) {
    var shown = new Set(shownIds);
    var lastShared = -1;
    freshIds.forEach(function (id, index) { if (shown.has(id)) lastShared = index; });
    var candidates = lastShared === -1 ? freshIds : freshIds.slice(0, lastShared);
    return candidates.filter(function (id) { return !shown.has(id); });
}

function itemsIn(root) {
    return Array.prototype.slice.call(root.querySelectorAll('.sp-notif-item[data-notif-id]'));
}

function idOf(item) {
    return item.getAttribute('data-notif-id');
}

/** What a live check compares: the state classes, the sentence and the time of the latest event. */
function signature(item) {
    var sentence = item.querySelector('.sp-notif-sentence');
    var time = item.querySelector('time');
    var classes = item.className.split(/\s+/).filter(function (c) { return c && c !== 'sp-notif-stale'; }).sort().join(' ');
    return classes + '|' + (sentence ? sentence.textContent.trim() : '') + '|' + (time ? time.getAttribute('datetime') : '');
}

/** The control that takes focus for an item: its link, else its checkbox, else its first control. */
function focusTarget(item) {
    if (!item) return null;
    return item.querySelector('.sp-notif-link') || item.querySelector('.sp-notif-select') ||
        item.querySelector('.sp-notif-action');
}

function parseFragment(html) {
    var box = document.createElement('div');
    box.innerHTML = html;
    return box.querySelector('.sp-notif-page');
}

export function notificationInbox() {
    return {
        i18n: {},
        state: 'inbox',
        busy: false,
        error: '',
        announcement: '',
        selectedCount: 0,
        pendingIds: [],
        announceEnabled: true,
        _filter: {},
        _paged: false,
        _held: false,
        _stale: false,
        _debounce: null,
        _version: 0,
        _root: null,
        _offs: [],

        init() {
            var el = this.$el;
            // $el is the element of the current handler in methods; keep the component's root.
            this._root = el;
            this.i18n = readI18n(el, {});
            this.state = el.dataset.state || 'inbox';
            this.announceEnabled = el.dataset.announce !== 'false';
            this._paged = el.dataset.paged === 'true';
            try {
                this._filter = JSON.parse(el.dataset.filter || '{}');
            } catch (_e) {
                this._filter = {};
            }
            // The controls that need this component are hidden until now.
            el.classList.add('sp-notif-inbox-live');

            var self = this;
            var rt = window.spRealtime;
            if (rt) {
                var check = function () { self.scheduleCheck(); };
                this._offs = [
                    rt.onUser('notification.changed', check),
                    rt.onResync(check),
                    rt.onPoll(check)
                ];
            }
        },

        destroy() {
            clearTimeout(this._debounce);
            this._offs.forEach(function (off) { off(); });
            this._offs = [];
        },

        get feed() { return this.$refs.feed; },
        get hasError() { return this.error !== ''; },
        get hasSelection() { return this.selectedCount > 0; },
        get hasPending() { return this.pendingIds.length > 0; },
        get selectedText() { return pluralize(this.selectedCount, this.i18n.selectedOne, this.i18n.selectedOther); },
        get pillText() { return pluralize(this.pendingIds.length, this.i18n.pillOne, this.i18n.pillOther); },

        // -- messages --------------------------------------------------------

        say(text) {
            if (!text) return;
            // Empty first, fill on the next tick: the same sentence twice is spoken again.
            var self = this;
            this.announcement = '';
            setTimeout(function () { self.announcement = text; }, 50);
        },

        fail(text) {
            this.error = text;
        },

        // -- selection -------------------------------------------------------

        selectedBoxes() {
            return Array.prototype.slice.call(this.feed.querySelectorAll('.sp-notif-select:checked'))
                .filter(function (box) { return !box.closest('[hidden]'); });
        },

        updateSelection() {
            // Rows hidden while a request is pending are not part of the selection.
            var boxes = Array.prototype.slice.call(this.feed.querySelectorAll('.sp-notif-select'))
                .filter(function (box) { return !box.closest('[hidden]'); });
            var checked = this.selectedBoxes().length;
            this.selectedCount = checked;
            var all = this.$refs.selectAll;
            if (all) {
                all.checked = boxes.length > 0 && checked === boxes.length;
                all.indeterminate = checked > 0 && checked < boxes.length;
            }
        },

        onFeedChange(event) {
            if (event.target && event.target.classList.contains('sp-notif-select')) this.updateSelection();
        },

        onSelectAllChange() {
            // The select-all module (a document listener) ticks the boxes; count after it.
            var self = this;
            setTimeout(function () { self.updateSelection(); }, 0);
        },

        clearSelection() {
            this.feed.querySelectorAll('.sp-notif-select:checked').forEach(function (box) { box.checked = false; });
            this.updateSelection();
            if (this.$refs.selectAll) this.$refs.selectAll.focus();
        },

        // -- holding the list while the user is in it -------------------------

        hold() { this._held = true; },

        release() {
            if (this.feed.contains(document.activeElement)) return;
            this._held = false;
            if (this._stale) this.scheduleCheck();
        },

        releaseOnBlur(event) {
            if (event.relatedTarget && this.feed.contains(event.relatedTarget)) return;
            if (this.feed.matches(':hover')) return;
            this._held = false;
            if (this._stale) this.scheduleCheck();
        },

        // -- counts ------------------------------------------------------------

        async refreshCounts() {
            try {
                var url = this._root.dataset.countsUrl;
                if (!url) return;  // a project text that matched nothing: there is nothing to count
                var res = await spFetch(url);
                if (!res.ok) return;
                var data = await res.json();
                this.applyCounts(data.total, data.by_kind || {});
            } catch (_e) {
                // Counts are a hint; the next change or poll tries again.
            }
        },

        applyCounts(total, byKind) {
            var setCount = function (node, value) {
                var text = node.lastChild;
                if (text && text.nodeType === 3) text.nodeValue = String(value);
                node.hidden = !value;
            };
            this._root.querySelectorAll('[data-notif-unread-total]').forEach(function (node) { setCount(node, total || 0); });
            this._root.querySelectorAll('[data-notif-kind-count]').forEach(function (node) {
                setCount(node, byKind[node.getAttribute('data-notif-kind-count')] || 0);
            });
        },

        // -- item actions -------------------------------------------------------

        onFeedClick(event) {
            var target = event.target;
            if (!target || !target.closest) return;
            var more = target.closest('a.sp-notif-load-more');
            if (more) {
                event.preventDefault();
                this.loadMore(more);
                return;
            }
            var action = target.closest('button[data-notif-action]');
            if (action) {
                event.preventDefault();
                this.runAction(action);
                return;
            }
            var link = target.closest('a[data-notif-open]');
            if (link) this.openItem(event, link);
        },

        /** Mark an unread item read and follow its link; a modified click (new tab) only marks it. */
        openItem(event, link) {
            var item = link.closest('.sp-notif-item');
            if (!item || !item.classList.contains('sp-notif-unread')) return;
            var request = this.patch(idOf(item), { read: true }, true);
            var modified = event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey;
            if (modified) {
                item.classList.remove('sp-notif-unread');
                return;
            }
            event.preventDefault();
            var href = link.href;
            var timeout = new Promise(function (resolve) { setTimeout(resolve, NAVIGATE_WAIT_MS); });
            Promise.race([request, timeout]).then(function () { window.location.assign(href); });
        },

        async patch(id, body, keepalive) {
            try {
                var res = await spFetch('/api/v1/notifications/' + encodeURIComponent(id) + '/', {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                    keepalive: !!keepalive
                });
                if (!res.ok) return null;
                return await res.json();
            } catch (_e) {
                return null;
            }
        },

        runAction(button) {
            var item = button.closest('.sp-notif-item');
            if (!item) return;
            this.error = '';
            var name = button.getAttribute('data-notif-action');
            if (name === 'read' || name === 'unread') return this.toggleRead(item, name === 'unread');
            if (name === 'done' || name === 'undone') return this.toggleDone(item, name === 'done');
            if (name === 'unwatch') return this.unwatch(item, button);
        },

        /** Read or unread in place; focus moves to the control that took the button's place. */
        async toggleRead(item, unread) {
            item.classList.toggle('sp-notif-unread', unread);
            this.focusAction(item, unread ? 'read' : 'unread');
            var data = await this.patch(idOf(item), { read: !unread });
            if (!data) {
                item.classList.toggle('sp-notif-unread', !unread);
                this.focusAction(item, unread ? 'unread' : 'read');
                this.fail(this.i18n.actionFailed);
                return;
            }
            // Marking unread can merge the row into another unread row of its group.
            if (data.id !== undefined && String(data.id) !== idOf(item)) {
                this.renumber(item, String(data.id));
                this.updateSelection();
            }
            this.say(unread ? this.i18n.markedUnread : this.i18n.markedRead);
            this.refreshCounts();
        },

        /**
         * Done (or back to the inbox). In a view the item leaves (the inbox and
         * unread tabs for done, the done tab for undone) it is hidden at once
         * and removed when the server agrees; focus goes to the next item.
         */
        async toggleDone(item, done) {
            var leaves = done ? this.state !== 'done' && this.state !== 'all' : this.state === 'done';
            var wasUnread = item.classList.contains('sp-notif-unread');
            var next = leaves ? this.neighbourFocus(item) : null;
            if (leaves) {
                item.hidden = true;
                this.focusElement(next);
            } else {
                item.classList.toggle('sp-notif-done', done);
                if (done) item.classList.remove('sp-notif-unread');
                this.focusAction(item, done ? 'undone' : 'done');
            }
            var data = await this.patch(idOf(item), { done: done });
            if (!data) {
                if (leaves) {
                    item.hidden = false;
                    this.focusAction(item, done ? 'done' : 'undone');
                } else {
                    item.classList.toggle('sp-notif-done', !done);
                    item.classList.toggle('sp-notif-unread', wasUnread);
                    this.focusAction(item, done ? 'done' : 'undone');
                }
                this.fail(this.i18n.actionFailed);
                return;
            }
            if (leaves) this.removeItems([item]);
            else if (data.id !== undefined && String(data.id) !== idOf(item)) this.renumber(item, String(data.id));
            this.say(done ? this.i18n.markedDone : this.i18n.movedToInbox);
            this.updateSelection();
            this.refreshCounts();
        },

        async unwatch(item, button) {
            var ref = button.getAttribute('data-notif-issue');
            button.disabled = true;
            try {
                var res = await spFetch('/api/v1/issues/' + encodeURIComponent(ref) + '/watchers/', { method: 'DELETE' });
                if (!res.ok) throw new Error('unwatch ' + res.status);
            } catch (_e) {
                button.disabled = false;
                this.fail(this.i18n.unwatchFailed);
                return;
            }
            // Every item of this issue loses its Unwatch control; focus stays on this item.
            var link = item.querySelector('.sp-notif-link');
            this.feed.querySelectorAll('button[data-notif-action="unwatch"]').forEach(function (b) {
                if (b.getAttribute('data-notif-issue') === ref) b.remove();
            });
            this.focusElement(link || this.focusAction(item, 'done'));
            this.say(String(this.i18n.unwatched || '').replace('%(ref)s', ref));
        },

        // -- bulk ----------------------------------------------------------------

        async bulkAction(event) {
            var action = event.currentTarget.getAttribute('data-notif-bulk');
            var boxes = this.selectedBoxes();
            if (!boxes.length || this.busy) return;
            var items = boxes.map(function (box) { return box.closest('.sp-notif-item'); });
            var ids = items.map(function (item) { return parseInt(idOf(item), 10); });
            var leaves = action === 'done' ? this.state !== 'done' && this.state !== 'all' : action === 'undone';
            var before = items.map(function (item) { return item.className; });
            this.busy = true;
            this.error = '';
            if (leaves) {
                items.forEach(function (item) { item.hidden = true; });
            } else if (action === 'read') {
                items.forEach(function (item) { item.classList.remove('sp-notif-unread'); });
            } else if (action === 'done') {
                items.forEach(function (item) { item.classList.remove('sp-notif-unread'); item.classList.add('sp-notif-done'); });
            }
            try {
                var res = await spFetch('/api/v1/notifications/bulk/', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ action: action, ids: ids })
                });
                if (!res.ok) throw new Error('bulk ' + res.status);
                await res.json();
            } catch (_e) {
                items.forEach(function (item, i) { item.hidden = false; item.className = before[i]; });
                this.fail(this.i18n.bulkFailed);
                this.busy = false;
                return;
            }
            this.busy = false;
            if (leaves) this.removeItems(items);
            this.feed.querySelectorAll('.sp-notif-select:checked').forEach(function (box) { box.checked = false; });
            this.updateSelection();
            var key = action === 'read' ? 'bulkRead' : action === 'done' ? 'bulkDone' : 'bulkUndone';
            this.say(pluralize(ids.length, this.i18n[key + 'One'], this.i18n[key + 'Other']));
            if (this.$refs.selectAll) this.$refs.selectAll.focus();
            this.refreshCounts();
        },

        /** "Mark all read" for the current filter (kind, project, issue), not just the loaded rows. */
        async markAllRead() {
            if (this.busy) return;
            this.busy = true;
            this.error = '';
            var filter = Object.assign({}, this._filter, { state: 'unread' });
            try {
                var res = await spFetch('/api/v1/notifications/bulk/', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ action: 'read', filter: filter })
                });
                if (!res.ok) throw new Error('bulk ' + res.status);
                await res.json();
                this.feed.querySelectorAll('.sp-notif-item.sp-notif-unread').forEach(function (item) {
                    item.classList.remove('sp-notif-unread');
                });
                this.say(this.i18n.allRead);
                this.refreshCounts();
            } catch (_e) {
                this.fail(this.i18n.bulkFailed);
            } finally {
                this.busy = false;
            }
        },

        // -- list helpers ----------------------------------------------------------

        /** Give an item the id of the row it merged into (or drop it when that row is shown already). */
        renumber(item, id) {
            var existing = this.feed.querySelector('.sp-notif-item[data-notif-id="' + id + '"]');
            if (existing && existing !== item) {
                this.removeItems([item]);
                // A selected row may have gone: the toolbar and select-all follow.
                this.updateSelection();
                return;
            }
            var old = idOf(item);
            item.setAttribute('data-notif-id', id);
            item.querySelectorAll('[data-notif-id]').forEach(function (node) { node.setAttribute('data-notif-id', id); });
            item.querySelectorAll('[data-notif-open]').forEach(function (node) { node.setAttribute('data-notif-open', id); });
            var box = item.querySelector('.sp-notif-select');
            if (box) box.value = id;
            var title = item.querySelector('#sp-notif-' + old + '-title');
            if (title) title.id = 'sp-notif-' + id + '-title';
            item.querySelectorAll('[aria-describedby="sp-notif-' + old + '-title"]').forEach(function (node) {
                node.setAttribute('aria-describedby', 'sp-notif-' + id + '-title');
            });
        },

        /** Remove items, and the day sections they leave empty. */
        removeItems(items) {
            this._version++;
            items.forEach(function (item) {
                var day = item.closest('.sp-notif-day');
                item.remove();
                if (day && !day.querySelector('.sp-notif-item')) day.remove();
            });
        },

        /** Where focus goes when *item* leaves: the next item's link, else the previous one's, else the heading. */
        neighbourFocus(item) {
            var all = itemsIn(this.feed).filter(function (i) { return !i.hidden; });
            var index = all.indexOf(item);
            var other = all[index + 1] || all[index - 1];
            return focusTarget(other) || this._root.querySelector('h1');
        },

        focusAction(item, name) {
            var button = item.querySelector('button[data-notif-action="' + name + '"]');
            this.focusElement(button);
            return button;
        },

        focusElement(node) {
            if (!node) return;
            if (node.tagName === 'H1' && !node.hasAttribute('tabindex')) node.setAttribute('tabindex', '-1');
            node.focus();
        },

        // -- load more ---------------------------------------------------------------

        async loadMore(link) {
            if (this.busy) return;
            this.busy = true;
            this.error = '';
            try {
                var res = await spFetch(link.getAttribute('data-fragment-url'), {
                    headers: { 'HX-Request': 'true' },
                    credentials: 'same-origin'
                });
                if (!res.ok || res.redirected) throw new Error('list ' + res.status);
                var page = parseFragment(await res.text());
                if (!page) throw new Error('list markup');
                var firstNew = this.appendPage(page, link.closest('.sp-notif-more'));
                this._version++;
                this.updateSelection();
                if (firstNew) this.focusElement(focusTarget(firstNew));
            } catch (_e) {
                this.fail(this.i18n.loadFailed);
            } finally {
                this.busy = false;
            }
        },

        /** Append a later page: its days after the shown ones, a continuing day merged; returns the first new item. */
        appendPage(page, moreBox) {
            var current = this.feed.querySelector('.sp-notif-page');
            var shown = new Set(itemsIn(this.feed).map(idOf));
            var firstNew = null;
            var anchor = moreBox || null;
            Array.prototype.slice.call(page.querySelectorAll('.sp-notif-day')).forEach(function (day) {
                // A row shown already (it moved up since) is not repeated.
                itemsIn(day).forEach(function (item) { if (shown.has(idOf(item))) item.remove(); });
                if (!day.querySelector('.sp-notif-item')) return;
                firstNew = firstNew || day.querySelector('.sp-notif-item');
                var days = current.querySelectorAll('.sp-notif-day');
                var last = days[days.length - 1];
                if (last && last.getAttribute('data-day') === day.getAttribute('data-day')) {
                    var list = last.querySelector('.sp-notif-list');
                    itemsIn(day).forEach(function (item) { list.appendChild(item); });
                } else {
                    current.insertBefore(day, anchor);
                }
            });
            if (moreBox) moreBox.remove();
            var nextMore = page.querySelector('.sp-notif-more');
            if (nextMore) current.appendChild(nextMore);
            return firstNew;
        },

        // -- live changes -----------------------------------------------------------------

        scheduleCheck() {
            var self = this;
            clearTimeout(this._debounce);
            this._debounce = setTimeout(function () { self.check(); }, CHECK_DEBOUNCE_MS);
        },

        /** Compare the first rows of this view with the server's and apply what changed without moving anything. */
        async check() {
            this.refreshCounts();
            if (this._paged) return;  // a later page (no-JS paging): the pill would mean nothing here
            if (this.busy) {
                // Loading a page or the new rows: compare once the list has settled.
                this.scheduleCheck();
                return;
            }
            var version = this._version;
            var limit = Math.min(CHECK_LIMIT_MAX,
                Math.max(CHECK_LIMIT_MIN, itemsIn(this.feed).length + this.pendingIds.length));
            var url = this._root.dataset.fragmentUrl + '&per_page=' + limit;
            var page;
            try {
                var res = await spFetch(url, { headers: { 'HX-Request': 'true' }, credentials: 'same-origin' });
                if (!res.ok || res.redirected) return;
                page = parseFragment(await res.text());
            } catch (_e) {
                return;
            }
            if (!page) return;
            if (version !== this._version || this.busy) {
                // The list changed while the rows were on their way: compare again.
                this.scheduleCheck();
                return;
            }
            var shownItems = itemsIn(this.feed);
            var fresh = itemsIn(page);
            var freshIds = fresh.map(idOf);
            var shownIds = shownItems.filter(function (i) { return !i.hidden; }).map(idOf);
            var added = newRowIds(freshIds, shownIds);
            var before = this.pendingIds.length;
            this.pendingIds = added;

            var byId = new Map();
            fresh.forEach(function (item) { byId.set(idOf(item), item); });
            // A shown row missing from the server's rows is gone from this view (done
            // elsewhere, merged) when a later shown row is still there or the server
            // has no more rows; it is dimmed in place rather than removed.
            var reachedEnd = !page.querySelector('.sp-notif-more');
            var lastShared = -1;
            shownIds.forEach(function (id, index) { if (byId.has(id)) lastShared = index; });
            var held = false;
            var staled = 0;
            var self = this;
            shownItems.forEach(function (item) {
                if (item.hidden) return;
                var id = idOf(item);
                var next = byId.get(id);
                if (!next) {
                    if ((reachedEnd || shownIds.indexOf(id) < lastShared) && !item.classList.contains('sp-notif-stale')) {
                        item.classList.add('sp-notif-stale');
                        staled += 1;
                    }
                    return;
                }
                if (signature(next) === signature(item)) {
                    item.classList.remove('sp-notif-stale');
                    return;
                }
                if (item.contains(document.activeElement) || item.matches(':hover') || self._held) {
                    held = true;
                    return;
                }
                var box = item.querySelector('.sp-notif-select');
                var nextBox = next.querySelector('.sp-notif-select');
                if (box && nextBox) nextBox.checked = box.checked;
                item.replaceWith(next);
            });
            this._stale = held;
            this.announceCheck(added.length > before ? added.length : 0, staled);
        },

        /** One sentence for a live check: new rows and rows gone from the view (two say() calls would cut each other off). */
        announceCheck(newCount, staleCount) {
            if (!this.announceEnabled) return;
            var parts = [];
            if (newCount) parts.push(pluralize(newCount, this.i18n.announceNewOne, this.i18n.announceNewOther));
            if (staleCount) parts.push(pluralize(staleCount, this.i18n.announceStaleOne, this.i18n.announceStaleOther));
            this.say(parts.join('; '));
        },

        /** The pill: show the new rows by reloading the first page of this view; focus goes to the first item. */
        async showNew() {
            this.busy = true;
            this.error = '';
            try {
                var res = await spFetch(this._root.dataset.fragmentUrl, {
                    headers: { 'HX-Request': 'true' },
                    credentials: 'same-origin'
                });
                if (!res.ok || res.redirected) throw new Error('list ' + res.status);
                var page = parseFragment(await res.text());
                if (!page) throw new Error('list markup');
                var current = this.feed.querySelector('.sp-notif-page');
                current.replaceWith(page);
                this._version++;
                this.pendingIds = [];
                this._stale = false;
                this.updateSelection();
                this.focusElement(focusTarget(page.querySelector('.sp-notif-item')) || this._root.querySelector('h1'));
                this.refreshCounts();
            } catch (_e) {
                this.fail(this.i18n.loadFailed);
            } finally {
                this.busy = false;
            }
        }
    };
}
