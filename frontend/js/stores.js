// The signed-in user's unread notification count: the header bell
// (components/notification-bell.js) seeds it from the server-rendered badge
// and keeps it current; anything else on the page may read it.
export const notifications = {
        unreadCount: 0,

        /** GET /counts/ -> its total, or null when it could not be read. */
        async fetchTotal() {
            try {
                var res = await spFetch('/api/v1/notifications/counts/');
                if (!res.ok) return null;
                var data = await res.json();
                return typeof data.total === 'number' ? data.total : null;
            } catch (_e) {
                return null;  /* notifications are non-critical */
            }
        },

        async refresh() {
            var total = await this.fetchTotal();
            if (total !== null) this.unreadCount = total;
        }
    };

export const sidebar = {
        collapsed: false,

        toggle() {
            this.collapsed = !this.collapsed;
        }
    };

// The live updates connection (lib/realtime.js), for the connection
// indicator (components/_live_status.html) and anything else that shows it.
// The state is mirrored into <html data-sp-realtime="..."> for CSS hooks and
// the browser tests.
export const realtime = {
        state: 'idle',

        get paused() {
            return this.state === 'reconnecting' || this.state === 'fallback';
        },

        setState(state) {
            this.state = state;
            document.documentElement.setAttribute('data-sp-realtime', state);
        }
    };
