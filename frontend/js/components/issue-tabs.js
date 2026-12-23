/**
 * The tabs under an issue's description: Activity, Development, Time,
 * Relations, Attachments.
 *
 * A tab can be opened by link: ``#development`` (or any other tab's name)
 * opens it on load and on a hash change, and so does ``?tab=development``
 * on load; opening a tab puts its name in the address so the link can be
 * copied. Activity is the default and keeps a
 * bare address. A hash that names no tab here (``#journal-12``, or a tab this
 * reader does not have) is left alone. Opening a tab dispatches
 * ``sp-show-tab-<name>``, which the lazily loaded tabs fetch on.
 *
 * The row is a WAI-ARIA tablist with manual activation: Left and Right move
 * focus to the previous or next tab (wrapping), Home and End to the first and
 * last, and Enter or Space opens the focused tab. Focus alone does not open a
 * tab, because most panels load content when first opened. Only the open tab
 * is in the Tab order (roving tabindex): the stop follows focus along the
 * row and returns to the open tab when focus leaves it; ``selected()`` and
 * ``tabIndex()`` feed the ``aria-selected`` and ``tabindex`` bindings.
 */
// Index of the tab a key moves focus to, from the current index and the tab count.
var KEY_MOVES = {
    ArrowRight: function (at, count) { return (at + 1) % count; },
    ArrowLeft: function (at, count) { return (at - 1 + count) % count; },
    Home: function () { return 0; },
    End: function (_at, count) { return count - 1; }
};

export function issueTabs() {
    return {
        tab: 'activity',

        init() {
            this._fromHash(false);
            var self = this;
            window.addEventListener('hashchange', function () { self._fromHash(true); });
        },

        /* ``aria-selected`` of the tab *name*. */
        selected(name) {
            return this.tab === name ? 'true' : 'false';
        },

        /* Roving tabindex: only the open tab takes focus from the Tab key. */
        tabIndex(name) {
            return this.tab === name ? '0' : '-1';
        },

        /* Keyboard navigation inside the tablist (bound with ``@keydown``). */
        onKey(event) {
            var current = event.target.closest('[role="tab"]');
            if (!current || event.altKey || event.ctrlKey || event.metaKey) return;
            // Enter opens a tab natively (a link's click); Space does not, so it is handled here.
            if (event.key === ' ') {
                event.preventDefault();
                this.show(current.getAttribute('data-tab'));
                return;
            }
            var tabs = Array.prototype.slice.call(event.currentTarget.querySelectorAll('[role="tab"]'));
            var at = tabs.indexOf(current);
            var next = KEY_MOVES[event.key] ? KEY_MOVES[event.key](at, tabs.length) : -1;
            if (next < 0) return;
            event.preventDefault();
            // The Tab stop moves with focus, so Tab from a focused tab leaves the row.
            tabs.forEach(function (tab, i) { tab.tabIndex = i === next ? 0 : -1; });
            tabs[next].focus();
        },

        /* When focus leaves the row, the Tab stop goes back to the open tab (bound with ``@focusout``). */
        onFocusOut(event) {
            var row = event.currentTarget;
            if (event.relatedTarget && row.contains(event.relatedTarget)) return;
            var open = this.tab;
            row.querySelectorAll('[role="tab"]').forEach(function (tab) {
                tab.tabIndex = tab.getAttribute('data-tab') === open ? 0 : -1;
            });
        },

        /* Open *name* and record it in the address. */
        show(name) {
            this._open(name, true);
            // The hash names the tab from now on; a ``?tab=`` the page was opened with would contradict it.
            var params = new URLSearchParams(window.location.search);
            params.delete('tab');
            var search = params.toString() ? '?' + params.toString() : '';
            var url = window.location.pathname + search + (name === 'activity' ? '' : '#' + name);
            history.replaceState(history.state, '', url);
        },

        _has(name) {
            var links = this.$el.querySelectorAll('[data-tab]');
            for (var i = 0; i < links.length; i++) {
                if (links[i].getAttribute('data-tab') === name) return true;
            }
            return false;
        },

        _fromHash(ready) {
            var name;
            try {
                name = decodeURIComponent(window.location.hash.slice(1));
            } catch (_e) {
                return;
            }
            if (!name && !ready) name = new URLSearchParams(window.location.search).get('tab') || '';
            if (!this._has(name)) return;
            this._open(name, ready);
            this.$el.scrollIntoView({ block: 'start' });
        },

        _open(name, ready) {
            this.tab = name;
            var el = this.$el;
            var fire = function () {
                el.dispatchEvent(new CustomEvent('sp-show-tab-' + name, { bubbles: true }));
            };
            // On load htmx binds its triggers on DOMContentLoaded, after Alpine starts.
            if (ready) {
                fire();
            } else if (document.readyState === 'loading') {
                document.addEventListener('DOMContentLoaded', function () { setTimeout(fire, 0); }, { once: true });
            } else {
                setTimeout(fire, 0);
            }
        }
    };
}
