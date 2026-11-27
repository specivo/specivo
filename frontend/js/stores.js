export const notifications = {
        unreadCount: 0,

        async refresh() {
            try {
                var res = await spFetch('/api/v1/notifications/counts/');
                if (res.ok) {
                    var data = await res.json();
                    this.unreadCount = data.total;
                }
            } catch (_e) {
                /* Silently ignore — notifications are non-critical */
            }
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
