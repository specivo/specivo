/* The accessible lists under a link graph: "Items in this graph" (every node,
   as a link to open it or a button to show a hub's items) and "Links in this
   graph" (every edge: its kind, its two ends and its provenance, the same
   lines the edge tooltip shows). Keyboard and screen reader users get here
   what the drawing shows on hover.

   Everything is built as DOM nodes with textContent: titles, refs and
   provenance names are stored text and never reach the page as HTML. */

import { edgeKindText, fill, isHub, nodeCategory, provenanceLines, quotesText, safeHref } from './link-graph-data';

function typeOrder(node, rootRef) {
    if (node.ref === rootRef) return 0;
    return { issue: 1, wiki_page: 2 }[node.type] || (isHub(node) ? 4 : 3);
}

/** How a node is named in the lists: an issue by key and subject, the rest by title. */
function itemName(node) {
    if (!node) return '';
    return node.type === 'issue' ? `${node.ref} ${node.title}` : (node.title || node.ref);
}

function span(className, text) {
    const el = document.createElement('span');
    if (className) el.className = className;
    el.textContent = text;
    return el;
}

function nodeRow(state, node, onExpand) {
    const { msg, types } = state.text;
    const li = document.createElement('li');
    li.className = 'sp-graph-item';
    li.append(span(`sp-graph-item-type sp-graph-item-type--${nodeCategory(node.type)}`, types[node.type] || node.type));
    const href = safeHref(node.url);
    const name = itemName(node);
    if (href) {
        const link = document.createElement('a');
        link.className = 'sp-graph-item-name';
        link.href = href;
        if (!href.startsWith('/')) link.rel = 'noopener noreferrer';
        link.textContent = name;
        li.append(link);
    } else {
        li.append(span('sp-graph-item-name', name));
    }
    if (isHub(node)) {
        if (typeof node.degree === 'number') li.append(span('sp-graph-item-meta', fill(msg('degree'), { count: node.degree })));
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'sp-btn sp-btn-ghost sp-btn-sm';
        const done = state.expanded.has(node.ref);
        button.disabled = done || state.capped;
        button.textContent = done ? msg('expanded') : msg('expand');
        button.addEventListener('click', () => onExpand(node.ref));
        li.append(button);
    } else if (node.status) {
        li.append(span('sp-graph-item-meta', node.status));
    }
    return li;
}

/** One edge: kind, "source → target" (read out as "from … to …"), its label and via, then its provenance. */
function linkRow(state, edge) {
    const { msg, kinds } = state.text;
    const source = itemName(state.nodes.get(edge.source)) || edge.source;
    const target = itemName(state.nodes.get(edge.target)) || edge.target;
    const li = document.createElement('li');
    li.className = 'sp-graph-link';
    li.append(span('sp-graph-link-kind', edgeKindText(kinds, edge)));
    const ends = document.createElement('span');
    ends.className = 'sp-graph-link-ends';
    const shown = span('', `${source} → ${target}`);
    shown.setAttribute('aria-hidden', 'true');
    ends.append(shown, span('sp-visually-hidden', fill(msg('link-ends'), { source, target })));
    li.append(ends);
    const details = [edge.label, edge.via, quotesText(msg, edge), edge.suggested ? msg('suggested') : ''].filter(Boolean);
    details.concat(provenanceLines(state.text, edge.provenance)).forEach((line) => {
        li.append(span('sp-graph-link-meta', line));
    });
    return li;
}

function renderItems(state, onExpand) {
    const items = Array.from(state.nodes.values()).sort((a, b) => (
        typeOrder(a, state.rootRef) - typeOrder(b, state.rootRef) || a.ref.localeCompare(b.ref)
    ));
    state.items.replaceChildren(...items.map((node) => nodeRow(state, node, onExpand)));
    if (state.count) state.count.textContent = `(${state.nodes.size})`;
}

function renderLinks(state) {
    if (!state.links) return;
    const order = (edge) => (edge.source === state.rootRef || edge.target === state.rootRef ? 0 : 1);
    const edges = Array.from(state.edges.values()).sort((a, b) => (
        order(a) - order(b) || a.source.localeCompare(b.source) || a.target.localeCompare(b.target)
        || a.kind.localeCompare(b.kind)
    ));
    state.links.replaceChildren(...edges.map((edge) => linkRow(state, edge)));
    // A focus stop only while there is something to scroll through.
    state.links.tabIndex = edges.length ? 0 : -1;
    if (state.linkCount) state.linkCount.textContent = `(${state.edges.size})`;
}

/** Fill both lists from *state*; *onExpand(ref)* shows a hub's items. */
export function renderLists(state, onExpand) {
    renderItems(state, onExpand);
    renderLinks(state);
}
