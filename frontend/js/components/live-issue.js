// Live indicator on the issue page (pages/issues/detail.html).
//
// The page is server-rendered and stays as it is: this component only tells
// the reader that someone else changed the issue. It subscribes to the
// issue's topic and
//
// - counts new comments and history entries (issue.commented, issue.updated)
//   and shows a pill above the activity list, "2 new updates. Show"; a click
//   reloads the activity block (its hx-trigger listens for refresh-activity
//   on body). The activity is never reloaded without that click, so the
//   scroll position and anything typed stay put; if a reply or a comment
//   edit inside the activity has unsaved text, the click asks first.
// - shows a banner offering a reload when a field or the description changed
//   (issue.updated with anything in `changed` but attachments and relations);
//   the Reload button asks first when a form on the page has unsaved input.
// - says the issue is no longer available when it is deleted, moved, or the
//   server drops the subscription (the reader lost access).
// - after a reconnect or a server resync, when events may have been missed,
//   shows the pill without a count ("There may be new updates. Show").
//
// The reader's own changes (actor_id), in this tab or another, show nothing.
// Events are thin (ids and field names) and reach only readers who may see
// them (the hub checks the audience, private notes included), so nothing
// here names a field or a person. The pill and the banners are announced
// once each through a polite live region unless the reader switched
// announcements off (data-announce).
//
// Configured through data attributes (data-topic, data-user-id,
// data-announce, data-i18n) and driven by plain property and method names,
// prefixed with "live" because the pill sits inside other components'
// scopes; so it works with the Alpine CSP build.

import { readI18n } from './header-timer';
import { normaliseTopic } from '../lib/realtime';
import { plural } from './live-board';
import { askConfirm } from '../modules/confirm-dialog';

/** `changed` entries that are history entries only: no field the page shows changed. */
var HISTORY_ONLY = ['attachment', 'relation'];
/** Input types that never hold anything the reader typed. */
var SKIPPED_TYPES = ['hidden', 'submit', 'button', 'reset', 'image'];
/** Server refusals of the subscription that mean the reader may no longer see the issue. */
var GONE_REASONS = ['not_found', 'forbidden'];

function sameId(a, b) {
    return a !== null && a !== undefined && b !== null && b !== undefined && String(a) === String(b);
}

/** Whether an issue.updated payload changed a field or the description (not just files or relations). */
export function changesFields(payload) {
    var changed = payload && Array.isArray(payload.changed) ? payload.changed : [];
    return changed.some(function (f) { return HISTORY_ONLY.indexOf(f) < 0; });
}

/**
 * What an event means for this page, for a reader with id *userId*:
 * {activity: bool, changed: bool, gone: null | 'deleted' | 'moved'}, or
 * null when it means nothing (another type, or the reader's own change).
 */
export function classify(event, userId) {
    if (!event || typeof event.type !== 'string') return null;
    var p = event.payload || {};
    if (sameId(p.actor_id, userId)) return null;
    switch (event.type) {
    case 'issue.commented':
        return {activity: true, changed: false, gone: null};
    case 'issue.updated':
        return {activity: true, changed: changesFields(p), gone: null};
    case 'issue.deleted':
        return {activity: false, changed: false, gone: 'deleted'};
    case 'issue.moved':
        return {activity: false, changed: false, gone: 'moved'};
    default:
        return null;
    }
}

function controls(root) {
    if (!root) return [];
    return Array.prototype.filter.call(root.querySelectorAll('input, textarea, select'), function (el) {
        if (el.disabled) return false;
        if (el.tagName === 'INPUT' && SKIPPED_TYPES.indexOf((el.type || '').toLowerCase()) >= 0) return false;
        // CodeMirror's own input buffer, not the text.
        return !el.closest('.CodeMirror');
    });
}

function currentValue(el) {
    var type = (el.type || '').toLowerCase();
    if (type === 'checkbox' || type === 'radio') return el.checked ? 'on' : '';
    if (type === 'file') return el.files && el.files.length ? 'files:' + el.files.length : '';
    if (el.tagName === 'SELECT') {
        return Array.prototype.filter.call(el.options, function (o) { return o.selected; })
            .map(function (o) { return o.value; }).join('\n');
    }
    return el.value;
}

/** The value the server rendered (for a control the page did not have when it was snapshotted). */
function defaultValue(el) {
    var type = (el.type || '').toLowerCase();
    if (type === 'checkbox' || type === 'radio') return el.defaultChecked ? 'on' : '';
    if (type === 'file') return '';
    if (el.tagName === 'SELECT') {
        var chosen = Array.prototype.filter.call(el.options, function (o) { return o.defaultSelected; });
        // A single select with no "selected" option shows its first one.
        if (!chosen.length && !el.multiple && el.options.length) chosen = [el.options[0]];
        return chosen.map(function (o) { return o.value; }).join('\n');
    }
    return el.defaultValue;
}

/** Each control's value under *root*, to compare against later. */
export function snapshotControls(root) {
    var snap = new WeakMap();
    controls(root).forEach(function (el) { snap.set(el, currentValue(el)); });
    return snap;
}

/**
 * Whether anything under *root* holds input the reader has not saved: a
 * control whose value differs from the snapshot (or, for one added since,
 * from what the server rendered), or a file picked for a comment.
 */
export function hasUnsavedInput(root, snap) {
    if (!root) return false;
    if (root.querySelector('.sp-att-tile-pending')) return true;
    return controls(root).some(function (el) {
        var before = snap && snap.has(el) ? snap.get(el) : defaultValue(el);
        return currentValue(el) !== before;
    });
}

export function liveIssue() {
    return {
        i18n: {},
        liveAnnouncement: '',
        livePillShown: false,
        liveCount: 0,
        liveUncertain: false,
        liveChanged: false,
        liveGone: false,
        liveMoved: false,
        _announce: true,
        _root: null,
        _topic: '',
        _userId: '',
        _journals: null,      // journal ids already counted
        _snapshot: null,
        _offs: [],
        _snapTimer: null,
        _sayTimer: null,
        _said: [],

        init() {
            var el = this.$el;
            this._root = el;
            this.i18n = readI18n(el, {});
            this._topic = el.dataset.topic || '';
            this._userId = el.dataset.userId || '';
            this._announce = el.dataset.announce !== 'false';
            this._journals = new Set();
            this._said = [];

            // What the controls hold once every component has set its initial
            // values, so a value Alpine filled in does not count as typed.
            var self = this;
            this._snapTimer = setTimeout(function () {
                self._snapTimer = null;
                self._snapshot = snapshotControls(self._root);
            }, 0);

            var rt = window.spRealtime;
            if (!rt || !this._topic) return;
            try {
                this._offs.push(rt.subscribe(this._topic, function (event) { self.onEvent(event); }, {
                    onRemoved: function (reason) { self.onRemoved(reason); },
                }));
            } catch (_e) {
                return;
            }
            this._offs.push(rt.onResync(function (info) {
                if (!info || !info.topic || info.topic === normaliseTopic(self._topic)) self.onResync();
            }));
        },

        destroy() {
            clearTimeout(this._snapTimer);
            clearTimeout(this._sayTimer);
            this._offs.forEach(function (off) { off(); });
            this._offs = [];
        },

        get livePillText() {
            if (this.liveUncertain || this.liveCount < 1) return this.i18n.pillUnknown || '';
            return plural(this.liveCount, this.i18n.pill, document.documentElement.lang);
        },

        // -- events ----------------------------------------------------------

        onEvent(event) {
            if (this.liveGone) return;
            var what = classify(event, this._userId);
            if (!what) return;
            if (what.gone) {
                this.markGone(what.gone === 'moved');
                return;
            }
            if (what.changed && !this.liveChanged) {
                this.liveChanged = true;
                this.say(this.bannerText('[data-testid="live-issue-changed"]'));
            }
            if (what.activity) {
                var journalId = event.payload && event.payload.journal_id;
                if (journalId === null || journalId === undefined) {
                    this.liveCount += 1;
                } else if (!this._journals.has(String(journalId))) {
                    this._journals.add(String(journalId));
                    this.liveCount += 1;
                }
                this.showPill();
            }
        },

        onRemoved(reason) {
            if (GONE_REASONS.indexOf(reason) >= 0) this.markGone(false);
        },

        onResync() {
            if (this.liveGone) return;
            this.liveUncertain = true;
            this.showPill();
        },

        markGone(moved) {
            if (this.liveGone) return;
            this.liveGone = true;
            this.liveMoved = !!moved;
            this.livePillShown = false;
            this.say(this.bannerText('[data-testid="live-issue-gone"]'));
        },

        showPill() {
            if (this.livePillShown) return;
            this.livePillShown = true;
            this.say(this.i18n.pillAnnounce || '');
        },

        // -- actions ---------------------------------------------------------

        activity() {
            return document.getElementById('issue-activity');
        },

        liveShowPending() {
            var activity = this.activity();
            if (!activity) return;
            // A reply or a comment edit inside the activity would be replaced.
            if (hasUnsavedInput(activity, this._snapshot) && !askConfirm(this.i18n.confirmActivity || '')) return;
            this.livePillShown = false;
            this.liveCount = 0;
            this.liveUncertain = false;
            this._journals = new Set();
            // The pill hides: keep the keyboard focus nearby without scrolling.
            if (this._root.contains(document.activeElement) && document.activeElement.closest('.sp-live-pill-inline')) {
                activity.focus({preventScroll: true});
            }
            document.body.dispatchEvent(new CustomEvent('refresh-activity'));
        },

        liveReload() {
            if (hasUnsavedInput(this._root, this._snapshot) && !askConfirm(this.i18n.confirmReload || '')) return;
            window.location.reload();
        },

        // -- announcements ---------------------------------------------------

        bannerText(selector) {
            var banner = this._root.querySelector(selector);
            var text = banner && banner.querySelector('.sp-live-banner-text');
            return text ? text.textContent.trim() : '';
        },

        say(text) {
            if (!text || !this._announce) return;
            // Sentences of one event (the banner and the pill) are read together.
            this._said.push(text);
            if (this._sayTimer) return;
            // Empty first, fill on the next tick: the same sentence twice is spoken again.
            var self = this;
            this.liveAnnouncement = '';
            this._sayTimer = setTimeout(function () {
                self._sayTimer = null;
                self.liveAnnouncement = self._said.join(' ');
                self._said = [];
            }, 50);
        },
    };
}
