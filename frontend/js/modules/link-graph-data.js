/* Link graph data helpers shared by the drawing (link-graph.js) and the
   accessible lists (link-graph-list.js): node categories, safe URLs, message
   placeholders, an edge's provenance as plain text lines, and the merging of
   several quotes into one link. Pure functions,
   no DOM. */

import { safeNextPath } from '../lib/safe-url';

const HUB_TYPES = new Set(['tag', 'component', 'metadata', 'version', 'sprint', 'user', 'concept', 'client']);

/** The category of a node: its colour and legend entry. */
export function nodeCategory(type) {
    if (['issue', 'wiki_page', 'attachment', 'decision', 'meeting', 'conversation', 'broken'].includes(type)) return type;
    if (type === 'commit' || type === 'pull_request') return 'development';
    if (HUB_TYPES.has(type)) return 'hub';
    return 'development';
}

export function isHub(node) {
    return Boolean(node) && HUB_TYPES.has(node.type);
}

/** A URL the graph may send the reader to: a path on this site (prefixed) or an http(s) URL; else ''. */
export function safeHref(url) {
    if (typeof url !== 'string' || !url) return '';
    if (url.charAt(0) === '/') {
        const path = safeNextPath(url);
        return path ? spUrl(path) : '';
    }
    return /^https?:\/\/[^\s]+$/i.test(url) ? url : '';
}

/** Fill a message's %(name)s placeholders. */
export function fill(message, values) {
    return String(message || '').replace(/%\((\w+)\)s/g, (match, name) => (name in values ? String(values[name]) : match));
}

/** The provenance fields the tooltip shows, as plain strings; null when the edge has none. */
export function provenanceOf(value) {
    if (!value || typeof value !== 'object') return null;
    const text = (v) => (typeof v === 'string' ? v : '');
    const agent = value.agent && typeof value.agent === 'object' ? value.agent : {};
    return {
        origin: text(value.origin),
        detail: text(value.detail),
        by: text(value.by),
        agent: text(agent.client) || text(agent.key),
        onBehalfOf: text(value.on_behalf_of),
        autonomous: value.autonomous === true,
        confirmation: text(value.confirmation),
        confirmedBy: text(value.confirmed_by),
    };
}

/** The tooltip lines of an edge's provenance: origin and detail, who, for whom, and the confirmation. */
export function provenanceLines(text, p) {
    if (!p || !p.origin) return [];
    const { msg, origins, confirmations } = text;
    const lines = [[origins[p.origin] || p.origin, p.detail].filter(Boolean).join(': ')];
    if (p.agent) lines.push(fill(msg('agent'), { name: p.agent }));
    else if (p.by) lines.push(fill(msg('by'), { name: p.by }));
    if (p.autonomous) lines.push(msg('autonomous'));
    else if (p.onBehalfOf === 'unknown') lines.push(msg('on-behalf-unknown'));
    else if (p.onBehalfOf) lines.push(fill(msg('on-behalf-of'), { name: p.onBehalfOf }));
    if (p.confirmation && p.confirmation !== 'explicit') {
        const state = confirmations[p.confirmation] || p.confirmation;
        lines.push(p.confirmedBy ? `${state} (${fill(msg('confirmed-by'), { name: p.confirmedBy })})` : state);
    }
    return lines;
}

/** Whether *edge* is one quote of a meeting or chat: a stored link to messages or passages. */
function isQuote(edge) {
    return typeof edge.id === 'string' && edge.id.startsWith('passage_link:');
}

/**
 * What tells one link from another. An edge with an id is its own row (two
 * decision links of different types to one item stay apart), but the quotes
 * an item has from one meeting or chat are one link per kind and link type.
 */
export function edgeKey(edge) {
    if (edge.id && !isQuote(edge)) return `id\u0000${edge.id}`;
    const parts = [edge.source, edge.target, edge.kind, edge.via || '', edge.relation_type || '', edge.label || ''];
    return (isQuote(edge) ? ['quote', ...parts] : parts).join('\u0000');
}

/** An edge of a response as the graph keeps it; its strings are stored text. */
export function newEdge(edge) {
    return {
        source: edge.source,
        target: edge.target,
        kind: String(edge.kind || ''),
        label: edge.label ? String(edge.label) : '',
        relation_type: edge.relation_type ? String(edge.relation_type) : '',
        via: edge.via ? String(edge.via) : '',
        broken: Boolean(edge.broken),
        suggested: edge.suggested === true,
        provenance: provenanceOf(edge.provenance),
        quotes: new Set(isQuote(edge) ? [edge.id] : []),
    };
}

/** Count one more quote on *known*, unless it was met before; who added them stays only when all agree. */
export function addQuote(known, edge) {
    if (!isQuote(edge) || known.quotes.has(edge.id)) return;
    known.quotes.add(edge.id);
    if (JSON.stringify(known.provenance) !== JSON.stringify(provenanceOf(edge.provenance))) known.provenance = null;
}

/** "2 quotes" for a link with several, else ''. */
export function quotesText(msg, edge) {
    return edge.quotes.size > 1 ? fill(msg('quotes'), { count: edge.quotes.size }) : '';
}

/** The kind of an edge as the reader sees it: "relation: blocks", "wiki link". */
export function edgeKindText(kinds, edge) {
    const kind = kinds[edge.kind] || edge.kind;
    return edge.relation_type ? `${kind}: ${edge.relation_type.replace(/_/g, ' ')}` : kind;
}
