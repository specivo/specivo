// Live issue boards: the board view of the issue list and the sprint board
// (pages/issues/_board.html).
//
// The board is server-rendered and works without JavaScript. This component
// keeps it current: it subscribes to the project topic, and when an event
// may change what the board shows it refetches the board fragment for the
// page's query string (data-fragment-url), with the page each lane shows
// (lanes page on their own, in place), and swaps it in. A refetch, not a
// DOM move, because a card can land on a column page that is not shown, and
// the counts, pagers and progress bar change with it; the server already
// renders all of that for this reader and these filters, and leaves out any
// card the reader may no longer see.
//
// The rules for every live surface apply: a remote change never moves focus
// or scrolls; while the pointer or the focus is inside the board, or when
// more than 10 changes are waiting, a pill ("Board updated, N changes.
// Refresh") holds them back. A held-back small batch applies once the board
// has been idle for 2 seconds; a large one waits for the click. Changed
// cards get a ring that fades (static for reduced motion) and the server's
// "moved by" chip, except for the reader's own changes; a polite live region
// reads out up to three of them.
//
// Configured through data attributes (data-topic, data-fragment-url,
// data-user-id, data-sprint-id, data-announce, data-i18n) and driven by plain
// property and method names, so it works with the Alpine CSP build. The
// client holds no issue text: every sentence comes from the server.

import { readI18n } from './header-timer';
import { normaliseTopic } from '../lib/realtime';

export var DEBOUNCE_MS = 500;
export var IDLE_MS = 2000;
export var HIGHLIGHT_MS = 4000;
/** More pending changes than this always wait behind the pill. */
export var PILL_THRESHOLD = 10;
/** The fragment endpoint renders chips for at most this many ids. */
export var MAX_CHANGED = 50;
var MAX_SENTENCES = 3;

/** issue.updated fields a card or its lane shows. */
export var CARD_FIELDS = [
    'status_id', 'subject', 'assigned_to_id', 'priority_id', 'tracker_id', 'sprint_id', 'is_private',
    // Not shown on the card, but a filter of the project board can depend on it.
    'fixed_version_id',
];
/** Changes that can make an issue already in the sprint (visible or not) appear on or leave the board. */
var VISIBILITY_FIELDS = ['assigned_to_id', 'is_private'];
var ISSUE_EVENTS = ['issue.created', 'issue.deleted', 'issue.moved', 'issue.updated'];

function sameId(a, b) {
    return a !== null && a !== undefined && b !== null && b !== undefined && String(a) === String(b);
}

/** Whether an issue.updated event changed a field the board shows. */
function changesCard(payload) {
    var changed = Array.isArray(payload.changed) ? payload.changed : [];
    return changed.some(function (f) { return CARD_FIELDS.indexOf(f) >= 0; });
}

/**
 * On a sprint board: whether the event's issue enters or leaves the sprint, or
 * may have become visible or hidden to this reader (an issue of the sprint the
 * board does not show yet carries no sprint in an issue.updated event).
 */
function touchesSprint(event, sprintId) {
    var p = event.payload || {};
    if (event.type === 'issue.created') return sameId(p.sprint_id, sprintId);
    if (event.type !== 'issue.updated') return false;
    if (p.sprint) return sameId(p.sprint.from, sprintId) || sameId(p.sprint.to, sprintId);
    var changed = Array.isArray(p.changed) ? p.changed : [];
    return changed.some(function (f) { return VISIBILITY_FIELDS.indexOf(f) >= 0; });
}

/**
 * Whether an event on the project topic may change this board.
 * ctx: {sprintId: id or null, hasCard(issueId) -> bool}.
 */
export function isRelevant(event, ctx) {
    if (!event || typeof event.type !== 'string') return false;
    if (event.type === 'project.changed') return true;
    if (ISSUE_EVENTS.indexOf(event.type) < 0) return false;
    var p = event.payload || {};
    if (event.type === 'issue.updated' && !changesCard(p)) return false;
    if (!ctx.sprintId) return true;
    // The sprint board: the issue is on it now, or enters or leaves it with this change.
    return ctx.hasCard(p.issue_id) || touchesSprint(event, ctx.sprintId);
}

/**
 * The pattern for *count* from *forms* (CLDR plural category -> text with
 * "%(num)s", rendered by the server in the page's language), filled in.
 */
export function plural(count, forms, lang) {
    forms = forms || {};
    var category;
    try {
        category = new Intl.PluralRules(lang || undefined).select(count);
    } catch (_e) {
        category = count === 1 ? 'one' : 'other';
    }
    var pattern = forms[category] || forms.other || '';
    return String(pattern).replace('%(num)s', String(count));
}

/** The live region's text: up to three sentences, then "and N more". */
export function announcementText(sentences, total, i18n, lang) {
    var shown = sentences.slice(0, MAX_SENTENCES);
    if (!shown.length) return total > 0 ? (i18n.updated || '') : '';
    var text = shown.join('. ');
    var more = total - shown.length;
    if (more > 0) text += ', ' + plural(more, i18n.more, lang);
    return text + '.';
}

/**
 * The fragment URL with the lane pages on screen ({statusId: page}, pages past 1)
 * and the changed ids (at most MAX_CHANGED) appended.
 */
export function fragmentUrl(base, changedIds, lanePages) {
    var parts = [];
    var lanes = Object.keys(lanePages || {}).filter(function (sid) {
        return /^[0-9]+$/.test(sid) && /^[0-9]+$/.test(String(lanePages[sid])) && Number(lanePages[sid]) > 1;
    }).map(function (sid) { return sid + ':' + lanePages[sid]; });
    if (lanes.length) parts.push('lanes=' + encodeURIComponent(lanes.join(',')));
    if (changedIds.length) parts.push('changed=' + changedIds.slice(0, MAX_CHANGED).map(encodeURIComponent).join(','));
    if (!parts.length) return base;
    return base + (base.indexOf('?') >= 0 ? '&' : '?') + parts.join('&');
}

function reducedMotion() {
    return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
}

export function liveBoard() {
    return {
        i18n: {},
        announcement: '',
        pendingCount: 0,
        pillShown: false,
        announceEnabled: true,
        _root: null,
        _topic: '',
        _url: '',
        _userId: '',
        _sprintId: null,
        _pending: null,       // issue id (string) -> true when someone else changed it
        _bulk: 0,             // changes announced by project.changed (no ids)
        _quiet: false,        // a resync asked for a refetch without highlights
        _held: false,
        _debounce: null,
        _idle: null,
        _version: 0,
        _inFlight: false,
        _again: false,
        _ids: null,           // ids of every issue on the board (all column pages)
        _dragging: false,     // a card is being dragged, or its "Move to" menu is open (board-dnd.js)
        _own: null,           // issue ids the reader is moving here: their echo is not a remote change
        _stale: false,        // the reader moved a card: the next refresh must happen, whatever else
        _offs: [],
        _highlightTimer: null,

        init() {
            var el = this.$el;
            this._root = el;
            this.i18n = readI18n(el, {});
            this._topic = el.dataset.topic || '';
            this._url = el.dataset.fragmentUrl || '';
            this._userId = el.dataset.userId || '';
            this._sprintId = el.dataset.sprintId || null;
            this.announceEnabled = el.dataset.announce !== 'false';
            this._pending = new Map();
            this._own = new Set();
            this.readIds();
            this.watchMoves(el);

            var rt = window.spRealtime;
            if (!rt || !this._topic || !this._url) return;
            var self = this;
            try {
                this._offs.push(rt.subscribe(this._topic, function (event) { self.onEvent(event); }));
            } catch (_e) {
                return;
            }
            this._offs.push(rt.onResync(function (info) {
                if (!info || !info.topic || info.topic === normaliseTopic(self._topic)) {
                    self._quiet = true;
                    self.schedule();
                }
            }));
        },

        destroy() {
            clearTimeout(this._debounce);
            clearTimeout(this._idle);
            clearTimeout(this._highlightTimer);
            this._offs.forEach(function (off) { off(); });
            this._offs = [];
        },

        /** Drag and drop on this board (modules/board-dnd.js) talks to us through DOM events. */
        watchMoves(el) {
            var self = this;
            var onDrag = function (e) {
                self._dragging = !!(e.detail && e.detail.active);
                if (self._dragging) {
                    self.hold();
                    return;
                }
                // A touch drag leaves no pointer over the board: release unless the reader is still in it.
                var content = self.content();
                var inside = content && (content.matches(':hover') || content.contains(document.activeElement));
                if (!inside) self.becameIdle();
                else if (self.pendingCount > 0 || self._quiet || self._stale) self.schedule();
            };
            var onMove = function (e) {
                var d = e.detail || {};
                var id = d.issueId === undefined ? null : String(d.issueId);
                if (id === null) return;
                if (d.phase === 'start') {
                    self._own.add(id);
                    return;
                }
                if (d.ok || d.refresh) {
                    // The server's board: counts, pagers, the card's new lane page. Sticky, so a
                    // refresh already in flight (older than the move) or a new drag cannot lose it.
                    self._stale = true;
                    if (self._inFlight) {
                        // That response predates the move: drop it and fetch again.
                        self._version++;
                        self._inFlight = false;
                        self._again = false;
                    }
                    self.refresh(true);
                }
                if (!d.ok) self._own.delete(id);
            };
            el.addEventListener('sp-board-drag', onDrag);
            el.addEventListener('sp-board-move', onMove);
            this._offs.push(function () {
                el.removeEventListener('sp-board-drag', onDrag);
                el.removeEventListener('sp-board-move', onMove);
            });
        },

        get hasPending() { return this.pillShown && this.pendingCount > 0; },
        get pillText() { return plural(this.pendingCount, this.i18n.pill, document.documentElement.lang); },

        content() {
            return this.$refs.content || this._root.querySelector('.sp-live-board-content');
        },

        readIds() {
            var inner = this._root.querySelector('.sp-board-inner');
            var raw = inner ? inner.getAttribute('data-board-ids') || '' : '';
            this._ids = new Set(raw ? raw.split(',') : []);
        },

        /** The page each lane shows (lanes page on their own, in place), so a refresh keeps them. */
        lanePages() {
            var pages = {};
            var content = this.content();
            if (!content) return pages;
            content.querySelectorAll('.kanban-column[data-status-id][data-lane-page]').forEach(function (col) {
                var page = parseInt(col.getAttribute('data-lane-page'), 10);
                if (page > 1) pages[col.getAttribute('data-status-id')] = page;
            });
            return pages;
        },

        hasCard(issueId) {
            return issueId !== null && issueId !== undefined && this._ids.has(String(issueId));
        },

        // -- events ----------------------------------------------------------

        onEvent(event) {
            var self = this;
            if (!isRelevant(event, {sprintId: this._sprintId, hasCard: function (id) { return self.hasCard(id); }})) return;
            var p = event.payload || {};
            if (event.type === 'issue.updated' && p.issue_id !== null && p.issue_id !== undefined &&
                    this._own.has(String(p.issue_id)) && sameId(p.actor_id, this._userId)) {
                // The echo of the reader's own move on this board: the refresh after it covers it.
                this._own.delete(String(p.issue_id));
                return;
            }
            if (event.type === 'project.changed') {
                this._bulk += Math.max(1, parseInt(p.count, 10) || 1);
            } else if (p.issue_id !== null && p.issue_id !== undefined) {
                var id = String(p.issue_id);
                var foreign = !sameId(p.actor_id, this._userId);
                this._pending.set(id, this._pending.get(id) || foreign);
            }
            this.updateCount();
            this.schedule();
        },

        updateCount() {
            this.pendingCount = this._pending.size + this._bulk;
        },

        schedule() {
            var self = this;
            clearTimeout(this._debounce);
            this._debounce = setTimeout(function () { self.decide(); }, DEBOUNCE_MS);
        },

        decide() {
            this._debounce = null;
            if (this._stale && !this._dragging) {
                // The reader's own move: show the server's board now, even under the pointer.
                this.refresh(true);
                return;
            }
            if (this.pendingCount === 0) {
                // Only a resync: refetch quietly once the board is free.
                if (this._quiet && !this._held) this.refresh();
                return;
            }
            if (this._held || this.pendingCount > PILL_THRESHOLD) {
                this.pillShown = true;
                return;
            }
            this.refresh();
        },

        // -- holding the board while the user is in it ------------------------

        hold(event) {
            // A tap leaves no pointer behind (touch devices may never send a leave).
            if (event && event.pointerType === 'touch') return;
            this._held = true;
            clearTimeout(this._idle);
            this._idle = null;
        },

        release(event) {
            if (event && event.pointerType === 'touch') return;
            var content = this.content();
            if (content && content.contains(document.activeElement)) return;
            this.becameIdle();
        },

        releaseOnBlur(event) {
            var content = this.content();
            if (event && event.relatedTarget && content && content.contains(event.relatedTarget)) return;
            if (content && content.matches(':hover')) return;
            this.becameIdle();
        },

        becameIdle() {
            this._held = false;
            var self = this;
            clearTimeout(this._idle);
            this._idle = setTimeout(function () {
                self._idle = null;
                if (self._held) return;
                // A large batch waits for the click; a small one or a resync applies now.
                if (self.pendingCount > PILL_THRESHOLD) return;
                if (self.pendingCount > 0 || self._quiet || self._stale) self.refresh();
            }, IDLE_MS);
        },

        applyPending() {
            // The pill hides once applied: keep the keyboard focus nearby, on the board.
            var content = this.content();
            if (content && this._root.contains(document.activeElement) && !content.contains(document.activeElement)) {
                content.focus({preventScroll: true});
            }
            this.refresh(true);
        },

        /** Put a batch that could not be applied back in front of the next one. */
        requeue(pending, bulk, quiet) {
            var self = this;
            pending.forEach(function (isForeign, id) {
                self._pending.set(id, self._pending.get(id) || isForeign);
            });
            this._bulk += bulk;
            this._quiet = this._quiet || quiet;
            this.updateCount();
        },

        // -- refetch and swap --------------------------------------------------

        async refresh(confirmed) {
            if (this._inFlight) {
                // The response in flight predates these changes: go again after it.
                this._again = true;
                return;
            }
            clearTimeout(this._debounce);
            this._debounce = null;
            var pending = this._pending;
            var bulk = this._bulk;
            var quiet = this._quiet && pending.size === 0 && bulk === 0;
            this._pending = new Map();
            this._bulk = 0;
            this._quiet = false;
            this.pillShown = false;
            this.updateCount();

            var foreign = [];
            var all = [];
            pending.forEach(function (isForeign, id) {
                all.push(id);
                if (isForeign) foreign.push(id);
            });

            var version = ++this._version;
            this._inFlight = true;
            var html = null;
            try {
                var res = await spFetch(fragmentUrl(this._url, foreign, this.lanePages()), {
                    credentials: 'same-origin',
                    headers: {Accept: 'text/html'},
                    redirect: 'error',
                });
                if (res.ok) html = await res.text();
            } catch (_e) {
                html = null;
            }
            this._inFlight = false;
            if (version !== this._version) return;
            if (html === null) {
                // The board stays as it is; the batch waits behind the pill, so a
                // click (or the next event) tries again.
                this.requeue(pending, bulk, quiet);
                this._again = false;
                if (this.pendingCount > 0) this.pillShown = true;
                return;
            }
            if (this._dragging || (this._held && !confirmed)) {
                // The pointer or focus came into the board while the request ran:
                // nothing moves under it; the batch waits behind the pill.
                this.requeue(pending, bulk, quiet);
                this._again = false;
                if (this.pendingCount > 0) this.pillShown = true;
                return;
            }
            this.swap(html);
            if (!quiet) {
                this.highlight(all);
                this.announce(foreign, bulk);
            }
            if (this._again) {
                this._again = false;
                this.schedule();
            }
        },

        swap(html) {
            var content = this.content();
            if (!content) return;
            var oldBoard = content.querySelector('.kanban-board');
            var left = oldBoard ? oldBoard.scrollLeft : 0;
            var columns = {};
            content.querySelectorAll('.kanban-column[data-status-id]').forEach(function (col) {
                var cards = col.querySelector('.kanban-cards');
                columns[col.getAttribute('data-status-id')] = {col: col.scrollTop, cards: cards ? cards.scrollTop : 0};
            });
            var pageX = window.scrollX;
            var pageY = window.scrollY;

            content.innerHTML = html;
            // htmx does not watch the DOM: wire the new lane pagers (hx-get) in.
            if (window.htmx) window.htmx.process(content);
            this.readIds();
            this._stale = false;
            this._own.clear();
            this._root.dispatchEvent(new CustomEvent('sp-board-swapped'));

            var board = content.querySelector('.kanban-board');
            if (board && left) board.scrollTo({left: left, behavior: 'instant'});
            content.querySelectorAll('.kanban-column[data-status-id]').forEach(function (col) {
                var saved = columns[col.getAttribute('data-status-id')];
                if (!saved) return;
                if (saved.col) col.scrollTop = saved.col;
                var cards = col.querySelector('.kanban-cards');
                if (cards && saved.cards) cards.scrollTop = saved.cards;
            });
            if (window.scrollX !== pageX || window.scrollY !== pageY) {
                window.scrollTo({left: pageX, top: pageY, behavior: 'instant'});
            }
            // kanbanScroll re-initialises with the new board (Alpine picks up the
            // new nodes) and recomputes its arrows; a resize event makes sure.
            window.dispatchEvent(new Event('resize'));
        },

        highlight(ids) {
            var content = this.content();
            if (!content || !ids.length) return;
            var cards = [];
            ids.forEach(function (id) {
                var card = content.querySelector('.kanban-card[data-issue-id="' + String(id).replace(/[^0-9]/g, '') + '"]');
                if (card) {
                    card.classList.add('sp-live-changed');
                    if (reducedMotion()) card.classList.add('sp-live-static');
                    cards.push(card);
                }
            });
            clearTimeout(this._highlightTimer);
            this._highlightTimer = setTimeout(function () {
                cards.forEach(function (card) { card.classList.remove('sp-live-changed', 'sp-live-static'); });
            }, HIGHLIGHT_MS);
        },

        announce(foreignIds, bulk) {
            if (!this.announceEnabled) return;
            var total = foreignIds.length + bulk;
            if (!total) return;
            var content = this.content();
            var sentences = [];
            foreignIds.forEach(function (id) {
                var card = content && content.querySelector('.kanban-card[data-issue-id="' + String(id).replace(/[^0-9]/g, '') + '"]');
                var text = card && card.getAttribute('data-live-announce');
                if (text) sentences.push(text);
            });
            this.say(announcementText(sentences, total, this.i18n, document.documentElement.lang));
        },

        say(text) {
            if (!text) return;
            // Empty first, fill on the next tick: the same sentence twice is spoken again.
            var self = this;
            this.announcement = '';
            setTimeout(function () { self.announcement = text; }, 50);
        },
    };
}
