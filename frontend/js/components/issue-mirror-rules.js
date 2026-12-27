/**
 * The rules and filters of the "Mirror issues" panel (_repository_issue_mirror_rules.html): a part
 * of the `projectIssueMirror` component, which mixes these members in. They read and write its
 * `form.rules`, `form.filters`, `errors` and `msg`.
 */
import {
    FILTER_LABELS_MAX, RULES_MAX, RULE_KINDS, STATES, fill, kindSource, kindTarget, moved, ruleClientErrors,
    ruleRow, sentRows, trackersInUse, withLabel, workflowGaps
} from '../lib/issue-mirror-rules.js';

export function issueMirrorRulesPart() {
    return {
        // {"<row key>.value" | "<row key>.target": message} from the server, until that field changes.
        ruleErrors: {},
        // Missing values are shown once someone tried or saved the rules.
        rulesChecked: false,
        // Said by the live region of the list after a rule was moved, added or removed.
        ruleNews: '',
        labelNews: '',
        // What is typed in the two label fields and not added yet.
        labelDraft: { with_labels: '', without_labels: '' },

        kindOptions() {
            var self = this;
            return RULE_KINDS.map(function (kind) { return { value: kind, label: self.msg['kind_' + kind.replace(':', '_')] }; });
        },

        stateOptions() {
            var self = this;
            return STATES.map(function (state) { return { value: state, label: self.msg['state_' + state] }; });
        },

        isState(row) {
            return kindSource(row.kind) === 'state';
        },

        /* What the row's last field picks: "tracker", "priority", "status", "assignee" or "tag". */
        targetOf(row) {
            return kindTarget(row.kind);
        },

        isListed(row) {
            return this.targetOf(row) !== 'assignee' && this.targetOf(row) !== 'tag';
        },

        targetOptions(row) {
            return { tracker: this.cfg.trackers, priority: this.cfg.priorities, status: this.cfg.statuses }[this.targetOf(row)] || [];
        },

        valueLabel(row) {
            return this.msg['value_' + kindSource(row.kind)];
        },

        targetLabel(row) {
            return this.msg['target_' + this.targetOf(row)];
        },

        ruleNumber(row) {
            return this.form.rules.indexOf(row) + 1;
        },

        ruleLabel(key, row) {
            return fill(this.msg[key], { n: this.ruleNumber(row) });
        },

        rulesFull() {
            return this.form.rules.length >= RULES_MAX;
        },

        addRule() {
            if (this.rulesFull()) return;
            var row = ruleRow(RULE_KINDS[0]);
            this.form.rules.push(row);
            this._tellRules('ruleAdded', { n: this.form.rules.length });
            this._focusLater('sp-mirror-rule-kind-' + row.key);
        },

        removeRule(row) {
            var index = this.form.rules.indexOf(row);
            this.form.rules = this.form.rules.filter(function (other) { return other.key !== row.key; });
            this._clearRule(row);
            this._tellRules('ruleRemoved', { n: index + 1, count: this.form.rules.length });
            var next = this.form.rules[Math.min(index, this.form.rules.length - 1)];
            this._focusLater(next ? 'sp-mirror-rule-remove-' + next.key : 'sp-mirror-rule-add');
        },

        canMove(row, step) {
            var to = this.form.rules.indexOf(row) + step;
            return to >= 0 && to < this.form.rules.length;
        },

        /* Move a rule by *step*; the button keeps the focus, so it can be pressed again. */
        moveRule(row, step) {
            if (!this.canMove(row, step)) return;
            this.form.rules = moved(this.form.rules, this.form.rules.indexOf(row), step);
            this._tellRules('ruleMoved', { n: this.ruleNumber(row), count: this.form.rules.length });
            this._focusLater('sp-mirror-rule-' + (step < 0 ? 'up' : 'down') + '-' + row.key);
        },

        async _tellRules(key, values) {
            this.ruleNews = '';
            await this.$nextTick();
            this.ruleNews = fill(this.msg[key], values);
        },

        /* Another kind has other values: what was chosen for the old one goes, a typed name stays. */
        onRuleKind(row, kind) {
            var states = this.isState(row);
            if (kindTarget(kind) !== this.targetOf(row)) {
                row.target = '';
                row.picked = null;
            }
            row.kind = kind;
            if (states !== this.isState(row)) row.value = '';
            this._clearRule(row);
        },

        pickRuleTarget(row, detail) {
            var id = parseInt(detail && detail.value, 10);
            if (!(id > 0)) return;
            row.picked = this.targetOf(row) === 'tag' ? this._pickedTag(detail, id) : this._picked(detail, id);
            this._clearRule(row, 'target');
            this._focusLater('sp-mirror-rule-clear-' + row.key);
        },

        clearRuleTarget(row) {
            row.picked = null;
            this._clearRule(row, 'target');
            this._focusLater('sp-mirror-rule-pick-' + row.key);
        },

        /* ---- Errors of a rule ---- */

        _clearRule(row, part) {
            var next = Object.assign({}, this.ruleErrors);
            (part ? [part] : ['value', 'target']).forEach(function (name) { delete next[row.key + '.' + name]; });
            this.ruleErrors = next;
        },

        ruleError(row, part) {
            var key = row.key + '.' + part;
            if (this.ruleErrors[key]) return this.ruleErrors[key];
            return this.submitted || this.rulesChecked ? this.msg[ruleClientErrors(this.form.rules)[key]] || '' : '';
        },

        ruleInvalid(row, part) {
            return this.ruleError(row, part) ? 'true' : null;
        },

        /* The row's error and, on its target, what the workflow refuses. */
        ruleDescribedBy(row, part) {
            var ids = this.ruleError(row, part) ? ['sp-mirror-rule-' + part + '-error-' + row.key] : [];
            if (part === 'target') {
                this.workflowWarnings().forEach(function (gap) { if (gap.row === row.key) ids.push('sp-mirror-gap-' + gap.key); });
            }
            return ids.length ? ids.join(' ') : null;
        },

        /* The id of the control that fixes the first rule error, or ''. */
        _firstRuleError() {
            var self = this;
            var row = this.form.rules.find(function (r) { return self.ruleError(r, 'value') || self.ruleError(r, 'target'); });
            if (!row) return '';
            if (this.ruleError(row, 'value')) return 'sp-mirror-rule-value-' + row.key;
            if (this.isListed(row)) return 'sp-mirror-rule-target-' + row.key;
            return 'sp-mirror-rule-' + (row.picked ? 'clear-' : 'pick-') + row.key;
        },

        /* ---- Without a matching rule ---- */

        nameOf(list, id) {
            var found = (list || []).find(function (item) { return String(item.id) === String(id); });
            return found ? found.name : '';
        },

        defaultTracker() {
            return this.nameOf(this.cfg.trackers, this.form.tracker_id) || this.msg.notChosen;
        },

        defaultPriority() {
            return this.nameOf(this.cfg.priorities, this.cfg.defaultPriorityId);
        },

        defaultAssignee() {
            return this.form.assignee ? this.form.assignee.label : this.msg.nobody;
        },

        /* ---- What the workflow would refuse ---- */

        /* One sentence per status rule and tracker that the workflow leaves without effect. */
        workflowWarnings() {
            var self = this;
            var gaps = workflowGaps(this.form.rules, trackersInUse(this.form.rules, this.form.tracker_id), this.cfg.workflow);
            return gaps.map(function (gap) {
                var from = gap.from.map(function (id) { return self.nameOf(self.cfg.statuses, id); }).filter(Boolean).join(', ');
                return {
                    key: gap.row.key + '-' + gap.tracker,
                    row: gap.row.key,
                    text: fill(self.msg.workflowGap, {
                        n: self.ruleNumber(gap.row),
                        tracker: self.nameOf(self.cfg.trackers, gap.tracker),
                        from: from,
                        to: self.nameOf(self.cfg.statuses, gap.to)
                    })
                };
            });
        },

        /* Said when the number of refused rules changes; the texts themselves stay quiet. */
        workflowNews() {
            var count = new Set(this.workflowWarnings().map(function (gap) { return gap.row; })).size;
            return count ? fill(this.msg.workflowNews, { count: count }) : '';
        },

        /* ---- Filters ---- */

        labelsFull(list) {
            return this.form.filters[list].length >= FILTER_LABELS_MAX;
        },

        addLabel(list) {
            var before = this.form.filters[list];
            var name = this.labelDraft[list].trim();
            this.form.filters[list] = withLabel(before, name);
            this.labelDraft[list] = '';
            if (name) this._tellLabels(this.form.filters[list].length > before.length ? 'labelAdded' : 'labelKnown', name);
            this._clear(list);
            if (this.labelsFull(list)) this._focusLater('sp-mirror-' + list + '-list');
        },

        async _tellLabels(key, name) {
            this.labelNews = '';
            await this.$nextTick();
            this.labelNews = fill(this.msg[key], { name: name });
        },

        removeLabelFrom(list, label) {
            this.form.filters[list] = this.form.filters[list].filter(function (other) { return other !== label; });
            this._clear(list);
            this._focusLater('sp-mirror-' + list);
        },

        /* A name typed and not added counts too: nobody expects it to be lost on Save. */
        _addTypedLabels() {
            var self = this;
            Object.keys(this.labelDraft).forEach(function (list) {
                if (self.labelDraft[list].trim()) self.addLabel(list);
            });
        },

        _sentRules() {
            return sentRows(this.form.rules);
        }
    };
}
