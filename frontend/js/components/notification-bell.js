// The notification bell in the page header.
//
// The server renders the badge (data-unread-count), so it is right before any
// script runs. From there the count lives in the `notifications` store and is
// refetched (debounced) whenever the user topic says `notification.changed`,
// after a reconnect (resync) and on every poll while the socket is not
// delivering, so a bell in fallback mode keeps working. The popup's list is
// the server fragment /partials/notifications/popup/, loaded when the
// Bootstrap dropdown opens and refetched on a change while it is open, unless
// the pointer or the focus is inside the list (a remote change never moves
// what the user is about to click, and never moves focus).
//
// Clicking an item's link marks it read and follows it; its "Mark read"
// control marks it read in place; "Mark all read" uses the bulk endpoint.
// A rising count is announced in a polite live region at most once every
// 10 seconds, and never when the user's live_announcements setting is off.
// Escape and focus return are the Bootstrap dropdown's own behaviour.
//
// Configured through data attributes (data-unread-count, data-announce,
// data-i18n) and driven by plain property and method names only, so it works
// with the Alpine CSP build.

import { readI18n } from './header-timer';

export var COUNT_DEBOUNCE_MS = 300;
export var ANNOUNCE_INTERVAL_MS = 10000;
var NAVIGATE_WAIT_MS = 1500;

/** The badge text: nothing at zero, "99+" above 99. */
export function badgeText(count) {
    if (!count || count < 0) return '';
    return count > 99 ? '99+' : String(count);
}

/** Pick the singular or the plural pattern and fill in %(num)s. */
export function pluralize(count, one, other) {
    var pattern = count === 1 ? one : other;
    return String(pattern || '').replace('%(num)s', badgeText(count) || String(count));
}

export function notificationBell() {
    return {
        i18n: {},
        announceEnabled: true,
        announcement: '',
        loading: false,
        loaded: false,
        open: false,
        busy: false,
        error: '',
        _debounce: null,
        _announceTimer: null,
        _lastAnnouncedAt: 0,
        _listHeld: false,
        _listStale: false,
        _offs: [],

        init() {
            this.i18n = readI18n(this.$el, {
                label: 'Notifications',
                labelOne: 'Notifications, %(num)s unread',
                labelOther: 'Notifications, %(num)s unread',
                announceOne: '%(num)s unread notification',
                announceOther: '%(num)s unread notifications',
                loadFailed: 'Could not load the notifications.',
                actionFailed: 'Could not update the notification.',
                markAllFailed: 'Could not mark the notifications read.'
            });
            this.announceEnabled = this.$el.dataset.announce !== 'false';
            // The server's count, when it rendered one; otherwise ask for it
            // rather than claim zero.
            var rendered = parseInt(this.$el.dataset.unreadCount, 10);
            if (isNaN(rendered)) {
                this.refreshCountNow();
            } else {
                this.store.unreadCount = rendered;
            }

            var self = this;
            this.$el.addEventListener('show.bs.dropdown', function () { self.onOpen(); });
            this.$el.addEventListener('hidden.bs.dropdown', function () { self.onClose(); });

            var rt = window.spRealtime;
            if (rt) {
                var refresh = function () { self.scheduleRefresh(); };
                this._offs = [
                    rt.onUser('notification.changed', refresh),
                    rt.onResync(refresh),
                    rt.onPoll(refresh)
                ];
            }
        },

        destroy() {
            clearTimeout(this._debounce);
            clearTimeout(this._announceTimer);
            this._offs.forEach(function (off) { off(); });
            this._offs = [];
        },

        get store() { return Alpine.store('notifications'); },
        get count() { return this.store.unreadCount; },
        get hasNoUnread() { return !this.count; },
        get badgeText() { return badgeText(this.count); },
        get buttonLabel() {
            if (!this.count) return this.i18n.label;
            return pluralize(this.count, this.i18n.labelOne, this.i18n.labelOther);
        },
        get isLoading() { return this.loading && !this.loaded; },
        get isNotLoaded() { return !this.loaded; },
        get hasError() { return this.error !== ''; },

        // -- the count -------------------------------------------------------

        /** A live event, a resync or a poll: refetch the count (and an open list) once things settle. */
        scheduleRefresh() {
            var self = this;
            clearTimeout(this._debounce);
            this._debounce = setTimeout(function () { self.refresh(); }, COUNT_DEBOUNCE_MS);
        },

        async refresh() {
            var total = await this.store.fetchTotal();
            if (total !== null) this.applyCount(total);
            if (this.open) {
                if (this._listHeld) {
                    this._listStale = true;
                } else {
                    await this.loadList();
                }
            }
        },

        applyCount(total) {
            var previous = this.store.unreadCount;
            this.store.unreadCount = total;
            if (total > previous) this.announce();
        },

        /** Say the count in the live region, at most once every 10 seconds (the latest count wins). */
        announce() {
            if (!this.announceEnabled) return;
            var self = this;
            var wait = this._lastAnnouncedAt + ANNOUNCE_INTERVAL_MS - Date.now();
            if (this._announceTimer) return;  // an announcement is already due; it reads the count then
            if (wait > 0) {
                this._announceTimer = setTimeout(function () {
                    self._announceTimer = null;
                    self.speak();
                }, wait);
                return;
            }
            this.speak();
        },

        speak() {
            if (!this.count) return;
            this._lastAnnouncedAt = Date.now();
            // Empty the region first and fill it on the next tick: a screen
            // reader only speaks a change, so the same sentence twice in a row
            // (the count fell and rose back) would otherwise be silent.
            var text = pluralize(this.count, this.i18n.announceOne, this.i18n.announceOther);
            var self = this;
            this.announcement = '';
            setTimeout(function () { self.announcement = text; }, 50);
        },

        // -- the popup -------------------------------------------------------

        onOpen() {
            this.open = true;
            this.loadList();
        },

        onClose() {
            this.open = false;
            this._listHeld = false;
            this._listStale = false;
        },

        async loadList() {
            this.loading = true;
            try {
                // HX-Request: a fragment, so the server skips the header's per-page queries.
                var res = await spFetch('/partials/notifications/popup/', {
                    headers: { 'HX-Request': 'true' },
                    credentials: 'same-origin'
                });
                if (!res.ok || res.redirected) throw new Error('popup ' + res.status);
                var html = await res.text();
                this.$refs.list.innerHTML = html;
                var popup = this.$refs.list.querySelector('.sp-notif-popup');
                if (popup && popup.dataset.unreadCount !== undefined) {
                    this.applyCount(parseInt(popup.dataset.unreadCount, 10) || 0);
                }
                this.loaded = true;
                this.error = '';
            } catch (_e) {
                if (!this.loaded) this.error = this.i18n.loadFailed;
            } finally {
                this.loading = false;
                this._listStale = false;
            }
        },

        // The list is held while the pointer or the focus is inside it; a
        // change that arrives meanwhile is applied when it is released.
        holdList() { this._listHeld = true; },

        releaseList() {
            if (this.$refs.list.contains(document.activeElement)) return;
            this._listHeld = false;
            if (this._listStale && this.open) this.loadList();
        },

        releaseListOnBlur(event) {
            if (event.relatedTarget && this.$refs.list.contains(event.relatedTarget)) return;
            if (this.$refs.list.matches(':hover')) return;
            this._listHeld = false;
            if (this._listStale && this.open) this.loadList();
        },

        onListClick(event) {
            var target = event.target;
            if (!target || !target.closest) return;
            var action = target.closest('[data-notif-action="read"]');
            if (action) {
                event.preventDefault();
                this.markRead(action);
                return;
            }
            var link = target.closest('a[data-notif-open]');
            if (link) this.openItem(event, link);
        },

        /** Mark the item read and follow its link; a modified click opens it as usual. */
        openItem(event, link) {
            var item = link.closest('.sp-notif-item');
            if (!item || !item.classList.contains('sp-notif-unread')) return;
            var request = this.patchRead(link.dataset.notifOpen, true);
            var modified = event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey;
            if (modified) {
                this.markItemRead(item);
                return;
            }
            event.preventDefault();
            var href = link.href;
            var timeout = new Promise(function (resolve) { setTimeout(resolve, NAVIGATE_WAIT_MS); });
            Promise.race([request, timeout]).then(function () { window.location.assign(href); });
        },

        async markRead(button) {
            var item = button.closest('.sp-notif-item');
            this.error = '';
            var ok = await this.patchRead(button.dataset.notifId, false);
            if (!ok) {
                this.error = this.i18n.actionFailed;
                return;
            }
            if (item) {
                this.markItemRead(item);
                // The control is gone: keep the keyboard user on the item.
                var link = item.querySelector('.sp-notif-link');
                if (link) link.focus();
            }
            await this.refreshCountNow();
        },

        async patchRead(id, keepalive) {
            try {
                var res = await spFetch('/api/v1/notifications/' + encodeURIComponent(id) + '/', {
                    method: 'PATCH',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ read: true }),
                    keepalive: keepalive
                });
                return res.ok;
            } catch (_e) {
                return false;
            }
        },

        async markAllRead() {
            if (this.busy) return;
            this.busy = true;
            this.error = '';
            try {
                var res = await spFetch('/api/v1/notifications/bulk/', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ action: 'read', filter: { state: 'unread' } })
                });
                if (!res.ok) throw new Error('bulk ' + res.status);
                var data = await res.json();
                var self = this;
                this.$refs.list.querySelectorAll('.sp-notif-item.sp-notif-unread').forEach(function (item) {
                    self.markItemRead(item);
                });
                this.applyCount(typeof data.unread_count === 'number' ? data.unread_count : 0);
                // A live change held back while the user was in the list (it
                // may have added rows) is applied now, so the list is current.
                if (this._listStale && this.open) await this.loadList();
            } catch (_e) {
                this.error = this.i18n.markAllFailed;
            } finally {
                this.busy = false;
            }
        },

        async refreshCountNow() {
            clearTimeout(this._debounce);
            var total = await this.store.fetchTotal();
            if (total !== null) this.applyCount(total);
        },

        /** Show an item as read without refetching: no dot, no hidden "Unread:" text, no control. */
        markItemRead(item) {
            item.classList.remove('sp-notif-unread');
            item.querySelectorAll('.sp-notif-dot, .sp-notif-sentence > .sp-visually-hidden, [data-notif-action="read"]')
                .forEach(function (el) { el.remove(); });
        }
    };
}
