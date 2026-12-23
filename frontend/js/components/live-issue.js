// Live indicator on the issue page (pages/issues/detail.html).
//
// The page is server-rendered and stays as it is: this component only tells
// the reader that someone else changed the issue. It subscribes to the
// issue's topic and
//
// - shows one notice, a pill above the activity tabs, with one action:
//   - only new activity (issue.commented, issue.updated with nothing but
//     files or relations in `changed`): "2 new updates. Show", counted; a
//     click opens the Activity tab and reloads the activity block (its
//     hx-trigger listens for refresh-activity on body). The activity is
//     never reloaded without that click, so the scroll position and anything
//     typed stay put; if a reply or a comment edit inside the activity holds
//     unsaved text, the click asks first. The comment composer is outside the
//     activity block and is never touched.
//   - a field, the title or the description changed (issue.updated with
//     anything else in `changed`): "This issue was changed. Show the latest
//     version"; a click reloads the whole page, asking first when the page
//     holds unsaved input, so the title, the description, the fields and the
//     activity all match the server. After that reload the focus is on the
//     issue's title and the page says it shows the latest version.
//   The page never shows a second notice for the same change: reloading only
//   the activity would show a history entry for a change the rest of the
//   page does not show.
// - says the issue is no longer available here when it is deleted, moved, or
//   the server drops the subscription (the reader lost access). A move seen
//   from the project it went to (the event names the new key) also offers a
//   reload, which the old key's redirect resolves.
// - after a reconnect or a server resync, when events may have been missed,
//   asks the server once what changed since the activity block was rendered
//   (GET /api/v1/issues/KEY/live-state/, with the newest history entry the
//   activity shows, [data-live-baseline], and the newest entry and the
//   lock_version the page's fields were rendered with, on the root). It
//   waits for the topic's subscription and for a reload of the activity
//   that is under way, and drops an answer that a reload overtook. Nothing
//   changed: nothing shows. New entries by someone else: the pill, counted.
//   A field changed: the pill offers the full reload. Resyncs close together
//   make one request; if it fails, the pill shows without a count ("There
//   may be new updates. Show"), as it did before the check existed. Its
//   click reloads the activity and then checks again, so a field change it
//   could not see then turns the pill into the full reload.
//
// The reader's own changes (actor_id), in this tab or another, show nothing.
// Events are thin (ids and field names) and reach only readers who may see
// them (the hub checks the audience, private notes included), so nothing
// here names a field or a person. The pill (once per appearance, and again
// when it turns into the full reload) and the gone notice are announced
// through a polite live region unless the reader switched announcements off
// (data-announce).
//
// "Unsaved input" is what the reader typed or picked: a control that got a
// trusted input or change event and still holds something, an edited
// Markdown editor, or a file waiting in a comment composer. Values that
// components fill in themselves (an editor loading the text it edits) do not
// count.
//
// Configured through data attributes (data-topic, data-user-id,
// data-announce, data-i18n) and driven by plain property and method names,
// all prefixed with "live" because the component wraps the whole page and
// every other component's scope sees them; so it works with the Alpine CSP
// build.

import { readI18n } from './header-timer';
import { normaliseTopic } from '../lib/realtime';
import { plural } from '../lib/plural';
import { askConfirm } from '../modules/confirm-dialog';

/** `changed` entries that are history entries only: no field the page shows changed. */
var HISTORY_ONLY = ['attachment', 'relation'];
/** Resyncs this close together (a reconnect, then the server's resync) make one request. */
export var CHECK_DEBOUNCE_MS = 500;
/** sessionStorage key: the topic of the page the pill's full reload was asked on, and when. */
export var RELOADED_KEY = 'sp-live-issue-reloaded';
/** A reload mark older than this is left over from a reload that never showed the page: ignored. */
export var RELOADED_MAX_AGE_MS = 30000;
/** After the reload, the confirmation waits this long past `load`, so screen readers finish the page first. */
var RELOADED_SAY_DELAY_MS = 1000;
/** Input types that never hold anything the reader typed. */
var SKIPPED_TYPES = ['hidden', 'submit', 'button', 'reset', 'image'];
/** Server refusals of the subscription that mean the reader may no longer see the issue. */
var GONE_REASONS = ['not_found', 'forbidden'];
var TEXT_TYPES = ['', 'text', 'search', 'email', 'url', 'tel', 'number', 'password', 'date', 'time',
    'datetime-local', 'month', 'week'];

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
 * {activity: bool, changed: bool, gone: null | 'deleted' | 'moved' | 'moved-here'},
 * or null when it means nothing (another type, or the reader's own change).
 * 'moved-here' is a move seen from the project the issue went to: its
 * event carries the new key, so a reload finds the issue.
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
        return {activity: false, changed: false, gone: p.issue_ref ? 'moved-here' : 'moved'};
    default:
        return null;
    }
}

/** The element a trusted input event marks as edited, or null for one that holds nothing typed. */
export function editedElement(target) {
    if (!target || !target.closest) return null;
    // Typing in a Markdown editor goes to CodeMirror's input buffer: the editor counts.
    var editor = target.closest('.EasyMDEContainer, .CodeMirror');
    if (editor) return editor.closest('.EasyMDEContainer') || editor;
    var tag = target.tagName;
    if (tag !== 'INPUT' && tag !== 'TEXTAREA' && tag !== 'SELECT') return null;
    if (tag === 'INPUT' && SKIPPED_TYPES.indexOf((target.type || '').toLowerCase()) >= 0) return null;
    return target;
}

/** Whether an element the reader edited still holds something unsaved. */
function holdsInput(el) {
    if (!el.isConnected) return false;
    if (el.tagName === 'INPUT' && el.type === 'file') return !!(el.files && el.files.length);
    if (el.tagName === 'TEXTAREA' || (el.tagName === 'INPUT' && TEXT_TYPES.indexOf((el.type || '').toLowerCase()) >= 0)) {
        // A cancelled reply empties its text: nothing is left to lose.
        return !el.disabled && String(el.value || '').trim() !== '';
    }
    // A choice that was changed (select, checkbox, radio) or an edited Markdown editor.
    return true;
}

/**
 * Whether anything under *scope* holds input the reader has not saved:
 * an element in *edited* that still holds something, or a file waiting in
 * a comment composer.
 */
export function hasUnsavedInput(scope, edited) {
    if (!scope) return false;
    if (scope.querySelector('.sp-att-tile-pending')) return true;
    var found = false;
    edited.forEach(function (el) {
        if (!found && scope.contains(el) && holdsInput(el)) found = true;
    });
    return found;
}

/**
 * What the page rendered, or null when there is nothing to compare:
 * {journal} the newest entry the activity block shows ([data-live-baseline],
 * moved on when the activity is reloaded), {page, lock} the newest entry and
 * the lock_version when the page and its fields were rendered (the root's
 * data-journal-id and data-lock-version, which never change).
 */
export function readBaseline(root) {
    var mark = root && root.querySelector('#issue-activity [data-live-baseline]');
    if (!mark) return null;
    var journal = parseInt(mark.getAttribute('data-journal-id'), 10);
    if (isNaN(journal)) return null;
    var page = parseInt(root.getAttribute('data-journal-id'), 10);
    var lock = parseInt(root.getAttribute('data-lock-version'), 10);
    return {journal: journal, page: isNaN(page) ? null : page, lock: isNaN(lock) ? null : lock};
}

/** The live-state query for a baseline from readBaseline(). */
export function liveStateQuery(base) {
    var query = '?since=' + base.journal;
    if (base.page !== null) query += '&fields_since=' + base.page;
    if (base.lock !== null) query += '&lock_version=' + base.lock;
    return query;
}

/**
 * What a live-state reply means for the page: {ids, extra, changed}.
 * *ids* are the new entries' ids above *floor* (the newest entry the
 * activity showed when the request was made) that *known* does not hold
 * yet; *extra* the entries the reply counted but did not list (more than
 * it lists); *changed* whether a field changed. Null for a reply that is
 * not one.
 */
export function readLiveState(reply, floor, known) {
    if (!reply || !Array.isArray(reply.new_journal_ids) || typeof reply.new_journals !== 'number') return null;
    var ids = [];
    reply.new_journal_ids.forEach(function (id) {
        var key = String(id);
        if (Number(id) > floor && !known.has(key) && ids.indexOf(key) < 0) ids.push(key);
    });
    var extra = Math.max(0, reply.new_journals - reply.new_journal_ids.length);
    return {ids: ids, extra: extra, changed: reply.fields_changed === true};
}

/** The tab's sessionStorage, or null where the browser refuses it. */
function sessionStore() {
    try {
        return window.sessionStorage || null;
    } catch (_e) {
        return null;
    }
}

/**
 * Remember, for the page that loads next in this tab, that the reader asked
 * for the latest version of *topic*. False when it could not be stored: the
 * reload then works without the follow-up.
 */
export function rememberReload(storage, topic, now) {
    if (!storage || !topic) return false;
    try {
        storage.setItem(RELOADED_KEY, JSON.stringify({topic: topic, at: now}));
        return true;
    } catch (_e) {
        return false;
    }
}

/**
 * What this page load makes of a reload mark: 'mine' when it is the reload
 * asked for on *topic* less than RELOADED_MAX_AGE_MS before *now*, 'other'
 * for any other mark (another issue, too old, unreadable), null for none.
 * The mark is used up either way.
 */
export function takeReload(storage, topic, now) {
    if (!storage) return null;
    try {
        var raw = storage.getItem(RELOADED_KEY);
        if (raw === null) return null;
        storage.removeItem(RELOADED_KEY);
        var mark = JSON.parse(raw);
        var fresh = mark && typeof mark.at === 'number' && now - mark.at >= 0 && now - mark.at < RELOADED_MAX_AGE_MS;
        return fresh && topic && mark.topic === topic ? 'mine' : 'other';
    } catch (_e) {
        return 'other';
    }
}

export function liveIssue() {
    return {
        liveI18n: {},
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
        _edited: null,        // elements the reader typed into or changed
        _offs: [],
        _sayTimer: null,
        _said: [],
        _liveCheckTimer: null,
        _liveChecking: false,   // a live-state request is in flight
        _liveCheckAgain: false, // a resync came while it was: ask once more after it
        _liveGen: 0,            // bumps when the activity block starts reloading
        _liveLoading: false,    // the activity block is reloading: check after it
        _liveWaitAfterLoad: false,
        _liveWaits: 0,          // short waits for the subscription before a check
        _liveFollowUp: false,   // the check after an uncertain Show: a failure shows nothing
        _liveDestroyed: false,

        init() {
            var el = this.$el;
            var self = this;
            this._root = el;
            this.liveI18n = readI18n(el, {});
            this._topic = el.dataset.topic || '';
            this._userId = el.dataset.userId || '';
            this._announce = el.dataset.announce !== 'false';
            this._journals = new Set();
            this._edited = new Set();
            this._said = [];

            var mark = function (event) {
                if (!event.isTrusted) return;
                var edited = editedElement(event.target);
                if (edited) self._edited.add(edited);
            };
            el.addEventListener('input', mark, true);
            el.addEventListener('change', mark, true);
            this._offs.push(function () {
                el.removeEventListener('input', mark, true);
                el.removeEventListener('change', mark, true);
            });

            // A reply that predates a reload of the activity would count what it now shows.
            var isActivity = function (event) {
                var target = (event.detail && event.detail.target) || event.target;
                return !!(target && target.id === 'issue-activity');
            };
            var loading = function (event) {
                if (!isActivity(event)) return;
                self._liveGen += 1;
                self._liveLoading = true;
            };
            var loaded = function (event) {
                if (!isActivity(event)) return;
                if (event.type === 'htmx:afterRequest' && event.detail && event.detail.successful) return;
                self._liveLoading = false;
                if (self._liveWaitAfterLoad) {
                    self._liveWaitAfterLoad = false;
                    self.liveScheduleCheck();
                }
            };
            el.addEventListener('htmx:beforeRequest', loading);
            el.addEventListener('htmx:afterSettle', loaded);
            el.addEventListener('htmx:afterRequest', loaded);
            this._offs.push(function () {
                el.removeEventListener('htmx:beforeRequest', loading);
                el.removeEventListener('htmx:afterSettle', loaded);
                el.removeEventListener('htmx:afterRequest', loaded);
            });

            this.liveAfterReload();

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
            clearTimeout(this._sayTimer);
            clearTimeout(this._liveCheckTimer);
            this._liveCheckTimer = null;
            this._liveDestroyed = true;
            this._offs.forEach(function (off) { off(); });
            this._offs = [];
        },

        get livePillText() {
            if (this.liveChanged) return this.liveI18n.pillChanged || '';
            if (this.liveUncertain || this.liveCount < 1) return this.liveI18n.pillUnknown || '';
            return plural(this.liveCount, this.liveI18n.pill, document.documentElement.lang);
        },

        // -- events ----------------------------------------------------------

        onEvent(event) {
            if (this.liveGone) return;
            var what = classify(event, this._userId);
            if (!what) return;
            if (what.gone) {
                this.markGone(what.gone === 'moved-here');
                return;
            }
            if (what.changed) this.liveMarkChanged();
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
            this.liveScheduleCheck();
        },

        // -- the check after a reconnect -------------------------------------

        liveScheduleCheck(delay) {
            if (this._liveDestroyed) return;
            var self = this;
            clearTimeout(this._liveCheckTimer);
            this._liveCheckTimer = setTimeout(function () {
                self._liveCheckTimer = null;
                self.liveCheck();
            }, delay === undefined ? CHECK_DEBOUNCE_MS : delay);
        },

        /** Whether to ask now; if not, the check is put off until it can be made. */
        liveReadyToCheck() {
            if (this._liveChecking) {
                this._liveCheckAgain = true;
                return false;
            }
            if (this._liveLoading) {
                // The activity is reloading: ask from what it will show.
                this._liveWaitAfterLoad = true;
                return false;
            }
            var rt = window.spRealtime;
            if (rt && typeof rt.isSubscribed === 'function' && !rt.isSubscribed(this._topic) && this._liveWaits < 20) {
                // Ask once the server delivers this topic's events again, so none falls in between.
                this._liveWaits += 1;
                this.liveScheduleCheck(250);
                return false;
            }
            this._liveWaits = 0;
            return true;
        },

        /** One request: what changed since the page and its activity were rendered. */
        async liveCheck() {
            if (this.liveGone || this._liveDestroyed || !this.liveReadyToCheck()) return;
            var sent = readBaseline(this._root);
            var key = this._topic.slice(this._topic.indexOf(':') + 1);
            var followUp = this._liveFollowUp;
            this._liveFollowUp = false;
            if (!sent || !key || typeof window.spFetch !== 'function') {
                this.liveCheckMissed(followUp);
                return;
            }
            var gen = this._liveGen;
            this._liveChecking = true;
            try {
                var resp = await window.spFetch('/api/v1/issues/' + encodeURIComponent(key) + '/live-state/' + liveStateQuery(sent),
                    {credentials: 'same-origin', headers: {Accept: 'application/json'}});
                if (!resp.ok) throw new Error('live state ' + resp.status);
                var reply = await resp.json();
                if (this._liveDestroyed) return;
                if (gen !== this._liveGen) {
                    // The activity was reloaded meanwhile: this answer may count what it shows now.
                    this._liveCheckAgain = true;
                } else {
                    this.liveApplyState(reply, sent);
                }
            } catch (_e) {
                this.liveCheckMissed(followUp);
            } finally {
                this._liveChecking = false;
                if (this._liveCheckAgain && !this._liveDestroyed) {
                    this._liveCheckAgain = false;
                    this.liveScheduleCheck();
                }
            }
        },

        liveApplyState(reply, sent) {
            if (this.liveGone) return;
            var what = readLiveState(reply, sent.journal, this._journals);
            if (!what) {
                this.liveCheckFailed();
                return;
            }
            if (what.changed) this.liveMarkChanged();
            var self = this;
            what.ids.forEach(function (id) { self._journals.add(id); });
            var added = what.ids.length + what.extra;
            if (added > 0) {
                this.liveCount += added;
                this.showPill();
            }
        },

        /**
         * A check that could not be made. After an uncertain pill the reader has
         * already loaded the activity (*followUp*): a second failure has nothing
         * new to say, so the pill stays away.
         */
        liveCheckMissed(followUp) {
            if (!this._liveDestroyed && !followUp) this.liveCheckFailed();
        },

        /** The check could not tell: say there may be news, as before it existed. */
        liveCheckFailed() {
            if (this.liveGone) return;
            this.liveUncertain = true;
            this.showPill();
        },

        markGone(canReload) {
            if (this.liveGone) return;
            var focusInside = this.focusIn('.sp-live-pill-inline');
            this.liveGone = true;
            this.liveMoved = !!canReload;
            this.livePillShown = false;
            if (focusInside) {
                // The control that had the focus hides: keep it on the notice that replaces it.
                var gone = this._root.querySelector('[data-testid="live-issue-gone"]');
                var self = this;
                if (gone) this.$nextTick(function () { if (self.liveGone) gone.focus({preventScroll: true}); });
            }
            this.say(this.bannerText('[data-testid="live-issue-gone"]'));
        },

        showPill() {
            if (this.livePillShown) return;
            this.livePillShown = true;
            this.say(this.liveI18n.pillAnnounce || '');
        },

        /** A field changed: the one notice becomes (or appears as) the full reload, announced once. */
        liveMarkChanged() {
            if (this.liveChanged) return;
            this.liveChanged = true;
            this.livePillShown = true;
            this.say(this.liveI18n.changedAnnounce || '');
        },

        focusIn(selector) {
            var box = this._root.querySelector(selector);
            return !!(box && box.contains(document.activeElement));
        },

        // -- actions ---------------------------------------------------------

        liveShowPending() {
            // A field changed: only the whole page shows it with the activity.
            if (this.liveChanged) {
                this.liveReload();
                return;
            }
            var activity = document.getElementById('issue-activity');
            if (!activity) return;
            var unsure = this.liveUncertain;
            // A reply or a comment edit inside the activity would be replaced.
            if (hasUnsavedInput(activity, this._edited) && !askConfirm(this.liveI18n.confirmActivity || '')) return;
            var focusInside = this.focusIn('.sp-live-pill-inline');
            this.livePillShown = false;
            this.liveCount = 0;
            this.liveUncertain = false;
            this._journals = new Set();
            // The new entries are on the Activity tab: open it if another one is showing.
            var tab = this._root.querySelector('.activity-tab[data-tab="activity"]');
            if (tab && !tab.classList.contains('active')) tab.click();
            // The pill hides: keep the keyboard focus nearby without scrolling.
            if (focusInside) activity.focus({preventScroll: true});
            document.body.dispatchEvent(new CustomEvent('refresh-activity'));
            // The pill could not tell what changed: ask again once the activity is reloaded,
            // so a field change turns it into the full reload.
            if (unsure) {
                this._liveFollowUp = true;
                this.liveScheduleCheck();
            }
        },

        liveReload() {
            if (hasUnsavedInput(this._root, this._edited) && !askConfirm(this.liveI18n.confirmReload || '')) return;
            // The reader asked for the latest version: the reloaded page starts at its title.
            // (Not for the gone notice's Reload, which follows a moved issue elsewhere.)
            if (this.liveChanged && !this.liveGone && rememberReload(sessionStore(), this._topic, Date.now())
                && 'scrollRestoration' in window.history) {
                window.history.scrollRestoration = 'manual';
            }
            window.location.reload();
        },

        /** After the pill's full reload: the focus on the issue's title, and a short confirmation. */
        liveAfterReload() {
            var mark = takeReload(sessionStore(), this._topic, Date.now());
            if (mark === null) return;
            // Any mark turned scroll restoration off for its reload: back to normal for this page.
            if ('scrollRestoration' in window.history) window.history.scrollRestoration = 'auto';
            if (mark !== 'mine') return;
            var title = this._root.querySelector('h1.issue-title');
            if (title) {
                if (!title.hasAttribute('tabindex')) {
                    title.setAttribute('tabindex', '-1');
                    // Only this focus needs it: a later click on the title does not focus it.
                    title.addEventListener('blur', function () { title.removeAttribute('tabindex'); }, {once: true});
                }
                title.focus();
            }
            // Said once the page has loaded and a moment more, so the heading is read first.
            var self = this;
            var later = function () {
                setTimeout(function () { if (!self._liveDestroyed) self.say(self.liveI18n.reloaded || ''); }, RELOADED_SAY_DELAY_MS);
            };
            if (document.readyState === 'complete') later();
            else window.addEventListener('load', later, {once: true});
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
