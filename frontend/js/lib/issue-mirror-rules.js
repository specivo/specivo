/**
 * The rules of an issue mirror as the "Mirror issues" panel edits them: rows for the form, the
 * block sent to the server, its errors by row, and what the workflow would refuse. No DOM here.
 *
 * A stored rule is {source, value, target, target_id}. The panel names source and target
 * together, as the row's *kind* ("label:tracker"): only these pairs exist.
 */

export var RULES_MAX = 100;
export var FILTER_LABELS_MAX = 20;

/** The kinds in the order the panel offers them; each has its words under the message key `kind_<source>_<target>`. */
export var RULE_KINDS = [
    'label:tracker', 'label:priority', 'label:tag', 'type:tracker',
    'state:status', 'assignee:assignee', 'priority:priority'
];

export var STATES = ['completed', 'not_planned', 'duplicate', 'reopened'];

export function kindSource(kind) {
    return String(kind).split(':')[0];
}

export function kindTarget(kind) {
    return String(kind).split(':')[1] || '';
}

/** *template* with each {name} replaced from *values*. */
export function fill(template, values) {
    return String(template || '').replace(/\{(\w+)\}/g, function (all, key) {
        return Object.prototype.hasOwnProperty.call(values, key) ? values[key] : all;
    });
}

var rowSeq = 0;

/** A row of the form; *picked* is {id, label, unknown} for a person or a tag, which are searched and not listed. */
export function ruleRow(kind, value, target, picked) {
    rowSeq += 1;
    return { key: rowSeq, kind: kind, value: value || '', target: target ? String(target) : '', picked: picked || null };
}

/** The rows of the stored *rules*; *name(target, id)* gives the {id, label, unknown} of a person or a tag. */
export function ruleRows(rules, name) {
    return (rules || []).map(function (rule) {
        var searched = rule.target === 'assignee' || rule.target === 'tag';
        return ruleRow(
            rule.source + ':' + rule.target, rule.value, rule.target_id, searched ? name(rule.target, rule.target_id) : null
        );
    });
}

function targetId(row) {
    var id = parseInt(row.picked ? row.picked.id : row.target, 10);
    return id > 0 ? id : null;
}

/** A row added and left as it was: it is not a rule yet, and is not sent. */
export function isBlank(row) {
    return row.value.trim() === '' && targetId(row) === null;
}

/** The rows that are sent, in order: the server's index n is the nth of these. */
export function sentRows(rows) {
    return rows.filter(function (row) { return !isBlank(row); });
}

export function ruleBlock(rows) {
    return sentRows(rows).map(function (row) {
        return { source: kindSource(row.kind), value: row.value.trim(), target: kindTarget(row.kind), target_id: targetId(row) };
    });
}

/** What is missing in the rows: {"<key>.value" | "<key>.target": message key}. */
export function ruleClientErrors(rows) {
    var out = {};
    sentRows(rows).forEach(function (row) {
        if (row.value.trim() === '') out[row.key + '.value'] = kindSource(row.kind) === 'state' ? 'errRuleState' : 'errRuleValue';
        if (targetId(row) === null) out[row.key + '.target'] = 'errRuleTarget';
    });
    return out;
}

// details.reason of a rule's error (and the problem of a tried rule) to the message key.
var RULE_REASONS = {
    unknown_target: 'ruleUnknownTarget',
    tracker_without_default_status: 'ruleNoDefaultStatus',
    tracker_requires_metadata: 'trackerRequiresMetadata',
    not_assignable: 'ruleNotAssignable',
    unknown_person: 'ruleUnknownPerson'
};

export function ruleReason(reason, msg) {
    var key = RULE_REASONS[reason];
    return (key && msg && msg[key]) || '';
}

/** The server's errors about rules, by row as in {@link ruleClientErrors}; *sent* are the rows that were sent. */
export function ruleServerErrors(body, sent, msg) {
    var out = {};
    ((body && body.errors) || []).forEach(function (err) {
        // A save names the block by its place in the settings, a trial sends it alone.
        var found = /^(?:settings\.)?issue_mirror\.rules\.(\d+)(?:\.(\w+))?/.exec(err.field || '');
        var row = found && sent[parseInt(found[1], 10)];
        if (!row) return;
        var key = row.key + (found[2] === 'value' ? '.value' : '.target');
        var text = ruleReason((err.details || {}).reason, msg) || String(err.message || '').replace(/^Value error, /, '');
        if (text && !out[key]) out[key] = text;
    });
    return out;
}

/** *rows* with the one at *index* moved by *step*; the same list when it cannot move. */
export function moved(rows, index, step) {
    var to = index + step;
    if (index < 0 || to < 0 || to >= rows.length) return rows;
    var next = rows.slice();
    next.splice(to, 0, next.splice(index, 1)[0]);
    return next;
}

/** *labels* plus *name*, unless it is blank, listed already (case ignored) or one too many. */
export function withLabel(labels, name) {
    var label = String(name || '').trim();
    var known = labels.some(function (other) { return other.toLowerCase() === label.toLowerCase(); });
    return !label || known || labels.length >= FILTER_LABELS_MAX ? labels : labels.concat([label]);
}

/**
 * The status rules the workflow would refuse: [{row, tracker, from: [status ids], to}], one per
 * rule and tracker.
 *
 * *workflow* is {tracker id: {start, moves: [[from, to]]}}, or null when there are no workflow
 * rules. The mirror changes a status only while it is the one it put there: its tracker's first
 * status, or what a rule set. So an issue is closed from the first status or the reopened one, and
 * reopened from what it was closed with, or from the first status when no rule names that state.
 * *from* holds the statuses the change is refused from.
 */
export function workflowGaps(rows, trackerIds, workflow) {
    if (!workflow) return [];
    var rules = sentRows(rows).filter(function (row) { return row.kind === 'state:status' && row.value && targetId(row); });
    var opened = rules.filter(function (row) { return row.value === 'reopened'; }).slice(0, 1).map(targetId);
    var closed = STATES.slice(0, 3).map(function (state) { return rules.find(function (row) { return row.value === state; }); });
    var gaps = [];
    rules.forEach(function (row) {
        trackerIds.forEach(function (tracker) {
            var facts = workflow[String(tracker)];
            if (!facts) return;
            var from = row.value === 'reopened'
                ? closed.map(function (rule) { return rule ? targetId(rule) : facts.start; })
                : [facts.start].concat(opened);
            var refused = from.filter(function (id, index) {
                return from.indexOf(id) === index && !mayMove(facts.moves, id, targetId(row));
            });
            if (refused.length) gaps.push({ row: row, tracker: tracker, from: refused, to: targetId(row) });
        });
    });
    return gaps;
}

function mayMove(moves, from, to) {
    return from === to || moves.some(function (move) { return move[0] === from && move[1] === to; });
}

/** The trackers mirrored issues can have: the chosen one and those that rules set. */
export function trackersInUse(rows, trackerId) {
    var ids = ruleBlock(rows).filter(function (rule) { return rule.target === 'tracker' && rule.target_id; }).map(function (rule) { return rule.target_id; });
    var own = parseInt(trackerId, 10);
    if (own > 0) ids.unshift(own);
    return ids.filter(function (id, index) { return ids.indexOf(id) === index; });
}
