/**
 * "Try with an issue" of the "Mirror issues" panel (_repository_issue_mirror_try.html): a part of
 * the `projectIssueMirror` component, which mixes these members in.
 *
 * Sends what the form holds now, saved or not, to POST .../issue-mirror/try/, which changes
 * nothing, and words the answer. A value the server is not sure of (`unsure`: GitHub has not told
 * it the labels, say) is never shown as a fact.
 */
import { fill, ruleReason } from '../lib/issue-mirror-rules.js';

/** The result as lines for the page; *look* gives names: value(field, id), rule(index) and tag(id). */
export function trialView(answer, look, msg) {
    var unsure = answer.unsure || [];
    var values = (answer.values || []).map(function (item) {
        var isUnsure = unsure.indexOf(item.field) !== -1;
        return {
            key: item.field,
            label: msg['field_' + item.field],
            value: isUnsure ? msg.tryNotKnown : item.name || look.value(item.field, item.value),
            because: becauseOf(item, isUnsure, look, msg),
            refused: item.allowed === false && !isUnsure ? msg.tryRefused : ''
        };
    });
    var tagsUnsure = unsure.indexOf('tag') !== -1;
    var tags = (answer.tag_ids || []).map(look.tag);
    if (tags.length || tagsUnsure) {
        values.push({
            key: 'tags', label: msg.field_tags, value: tagsUnsure ? msg.tryNotKnown : tags.join(', '), because: '', refused: ''
        });
    }
    return {
        title: fill(msg.tryTitle, { ref: answer.ref, key: answer.issue_key }),
        issue: answer.issue_key,
        filtered: answer.filtered ? msg['filtered_' + answer.filtered] || msg.filtered : '',
        // What is not known matters only where it leaves a value or the filters open.
        unknown: unsure.length || answer.filtered === 'labels_unknown' ? partNames(answer.unknown || [], msg) : '',
        values: values,
        rules: ruleLines(answer.rules || [], look, msg)
    };
}

function partNames(parts, msg) {
    return parts.map(function (part) { return msg['part_' + part] || part; }).join(', ');
}

function becauseOf(item, unsure, look, msg) {
    if (unsure) return '';
    if (item.rule !== null && item.rule !== undefined) return fill(msg.tryByRule, { n: look.rule(item.rule) });
    if (item.field === 'version') return item.name ? msg.tryByMilestone : msg.tryNoMilestone;
    return msg.tryDefault;
}

/* The rules that match or could; the others are only counted. */
function ruleLines(rules, look, msg) {
    var lines = [];
    var others = 0;
    rules.forEach(function (rule) {
        var text = ruleReason(rule.matches === false ? '' : rule.problem, msg);
        if (!text && rule.matches === false) {
            others += 1;
            return;
        }
        if (!text) text = rule.matches === null ? msg.ruleMaybe : rule.applies ? msg.ruleApplies : msg.ruleOverruled;
        lines.push({ key: rule.index, text: fill(msg.tryRule, { n: look.rule(rule.index), result: text }) });
    });
    if (others) lines.push({ key: 'others', text: fill(msg.ruleOthers, { count: others }) });
    return lines;
}

export function issueMirrorTrialPart() {
    return {
        tryNumber: '',
        trying: false,
        tryError: '',
        // The error is about the number, not about the rules or the connection.
        tryNumberInvalid: false,
        // What is said when a result arrives; the result itself is read by the person.
        tryNews: '',
        tryResult: null,
        // Counts the drafts: an answer about an earlier one is dropped.
        _draft: 0,

        /* Another rule or number: the result on the page is no longer about it. */
        forgetTrial() {
            this._draft += 1;
            this.tryResult = null;
            this.tryNews = '';
        },

        _forgetTryError() {
            this.tryError = '';
            this.tryNumberInvalid = false;
        },

        _tryBody() {
            var block = this._block();
            // Without a tracker the block cannot be on; the answer is the same either way.
            block.enabled = block.tracker_id !== null;
            return { number: parseInt(this.tryNumber, 10), issue_mirror: block };
        },

        async tryRules() {
            if (this.trying) return;
            this.forgetTrial();
            this._forgetTryError();
            if (!/^\s*#?[1-9]\d{0,8}\s*$/.test(this.tryNumber)) {
                await this._tryFailed(this.msg.errTryNumber, true);
                return;
            }
            this.tryNumber = this.tryNumber.replace(/[#\s]/g, '');
            this._addTypedLabels();
            this.rulesChecked = true;
            if (this._firstRuleError()) {
                await this._tryFailed(this.msg.errTryFields);
                this._focusLater(this._firstRuleError());
                return;
            }
            this.trying = true;
            // The typed labels just became a part of the form: let the watcher see that first.
            await this.$nextTick();
            var draft = this._draft;
            var sent = this._sent();
            try {
                var res = await this._request('POST', 'issue-mirror/try/', this._tryBody());
                var body = await res.json().catch(function () { return {}; });
                if (draft !== this._draft) await this._tryFailed(this.msg.tryOutdated);
                else if (res.ok) this._tryShown(trialView(body, this._lookup(sent.rules), this.msg));
                else await this._tryRefused(res, body, sent);
            } catch (_e) {
                await this._tryFailed(this.msg.connectFailed);
            }
            this.trying = false;
        },

        _tryShown(view) {
            this.tryResult = view;
            var refused = view.values.filter(function (value) { return value.refused; }).length;
            this.tryNews = [
                view.title + '.', view.filtered, view.unknown ? this.msg.tryNotKnown + ': ' + view.unknown + '.' : '',
                refused ? fill(this.msg.tryNewsRefused, { count: refused }) : '', this.msg.tryNewsBelow
            ].filter(Boolean).join(' ');
        },

        async _tryRefused(res, body, sent) {
            var first = body.errors && body.errors[0];
            if (res.status === 404) {
                await this._tryFailed(this.msg.tryNotMirrored, true);
            } else if (this._serverErrors(body, sent)) {
                await this._tryFailed(this.msg.errTryFields);
                this._focusFirstError();
            } else {
                await this._tryFailed((first && first.message) || this.msg.tryFailed);
            }
        },

        /* Cleared for a moment, so the same text again is a change and is announced. */
        async _tryFailed(text, aboutNumber) {
            this._forgetTryError();
            await this.$nextTick();
            this.tryError = text;
            this.tryNumberInvalid = !!aboutNumber;
            if (aboutNumber) this._focusLater('sp-mirror-try-number');
        },

        _lookup(sent) {
            var self = this;
            var lists = { tracker: this.cfg.trackers, priority: this.cfg.priorities, status: this.cfg.statuses };
            return {
                rule: function (index) { return sent[index] ? self.ruleNumber(sent[index]) : index + 1; },
                tag: function (id) { return self._tagName(id).label; },
                value: function (field, id) {
                    if (id === null || id === undefined) return self.msg.nothing;
                    return lists[field] ? self.nameOf(lists[field], id) : self._personName(id).label;
                }
            };
        }
    };
}
