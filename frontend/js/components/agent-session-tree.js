/**
 * Project > Agent sessions: one parent session and its subagents in the list.
 *
 * The server renders every loaded child row; without JavaScript they are all
 * shown. With it, the group gets the class `sp-asl-js` and the CSS shows the
 * first five children (three on a phone, or only the issue filter's matches),
 * until "Show N more subagents" sets `showAll`. The disclosure button folds
 * the children away. Which parents are folded is kept in the URL hash only
 * (`#folded=12,15`), never on the server, so a reload or a shared link keeps it.
 */
var HASH_KEY = 'folded';

function foldedIds() {
    var match = new RegExp('(?:^#|&)' + HASH_KEY + '=([0-9,]*)').exec(window.location.hash || '');
    if (!match || !match[1]) {
        return [];
    }
    return match[1].split(',').filter(function (part) { return part !== ''; });
}

function writeFolded(ids) {
    var hash = ids.length ? '#' + HASH_KEY + '=' + ids.join(',') : '';
    var url = window.location.pathname + window.location.search + hash;
    try {
        window.history.replaceState(window.history.state, '', url);
    } catch (_e) {
        // A sandboxed frame can refuse; the state then lasts until the page is left.
    }
}

export function agentSessionTree(initial) {
    var id = String((initial && initial.id) || '');
    return {
        id: id,
        open: foldedIds().indexOf(id) === -1,
        showAll: false,

        get groupClass() {
            return {
                'sp-asl-js': true,
                'sp-asl-folded': !this.open,
                'sp-asl-all': this.showAll
            };
        },

        get expanded() {
            return this.open ? 'true' : 'false';
        },

        get moreHidden() {
            return this.showAll || !this.open;
        },

        toggle() {
            this.open = !this.open;
            var ids = foldedIds().filter(function (part) { return part !== id; });
            if (!this.open) {
                ids.push(id);
            }
            writeFolded(ids);
        },

        showMore() {
            this.showAll = true;
            // The button goes away: move focus to the first row it revealed.
            var root = this.$el;
            this.$nextTick(function () {
                var link = root.querySelector('.sp-asl-beyond a, .sp-asl-beyond-sm a, .sp-asl-other a');
                if (link) {
                    link.focus();
                }
            });
        }
    };
}

/**
 * The one-line hint above the list when no session of the project has reporter data.
 * Dismissed per user in this browser (localStorage, keyed by the user id); without storage or
 * JavaScript it simply stays.
 */
export function agentSessionsHint(initial) {
    var key = 'sp-agent-sessions-reporter-hint:' + String((initial && initial.user) || '');
    return {
        dismissed: false,

        init() {
            try {
                this.dismissed = window.localStorage.getItem(key) === '1';
            } catch (_e) {
                this.dismissed = false;
            }
        },

        dismiss() {
            this.dismissed = true;
            var title = document.getElementById('as-title');
            if (title) {
                title.focus();
            }
            try {
                window.localStorage.setItem(key, '1');
            } catch (_e) {
                // Private mode or blocked storage: hidden for this page view only.
            }
        }
    };
}
