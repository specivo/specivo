/* The inbox of client requests (pages/conversations/requests.html) kept up to date without a new page.

   When a request changes, here or elsewhere, the page is read again at its own address and compared: a row that
   says something else is put in place, one that left the tab goes, a new one comes in its order, and all other
   rows stay as they are, also under the reader's focus. The numbers on the tabs and what stands under the list
   come along. The time a request has waited differs from minute to minute and is only updated in its place. */

import { oneAtATime, readPage } from '../lib/chat-forms';
import { leavePage, onRequestChange, requestText, sayRead, sayRequest } from './request-actions';

const state = { box: null, list: null };

const idOf = (row) => row.getAttribute('data-sp-request');

/** What a row says, without the time it has waited. */
function contentOf(row) {
    const copy = row.cloneNode(true);
    copy.querySelectorAll('[data-sp-request-age]').forEach((el) => { el.textContent = ''; });
    copy.querySelectorAll('[aria-busy]').forEach((el) => el.removeAttribute('aria-busy'));
    return copy.outerHTML.replace(/\s+/g, ' ');
}

/** Where the focus stands in the list: its row, the button in it, and the row's place. */
function focusInList() {
    const row = document.activeElement && document.activeElement.closest('[data-sp-inbox-list] > li');
    if (!row) return null;
    return {
        id: idOf(row),
        action: document.activeElement.getAttribute('data-sp-request-do'),
        index: Array.from(state.list.children).indexOf(row),
    };
}

function restoreFocus(was) {
    const row = document.getElementById(`sp-request-${was.id}`);
    if (row && row.contains(document.activeElement)) return;
    const button = row && was.action && row.querySelector(`[data-sp-request-do="${was.action}"]`);
    const next = row || state.list.children[Math.min(was.index, state.list.children.length - 1)];
    const none = state.box.querySelector('[data-sp-inbox-none]');
    (button || next || none || state.box.querySelector('[data-sp-inbox-heading]')).focus();
}

/** Put the rows of *fresh* in place; true when a row came or went. */
function patchRows(fresh) {
    const old = new Map(Array.from(state.list.children, (row) => [idOf(row), row]));
    const rows = Array.from(fresh.children, (row) => {
        const here = old.get(idOf(row));
        old.delete(idOf(row));
        if (!here) return document.importNode(row, true);
        if (contentOf(here) !== contentOf(row)) {
            const changed = document.importNode(row, true);
            here.replaceWith(changed);
            return changed;
        }
        const age = here.querySelector('[data-sp-request-age]');
        if (age) age.textContent = row.querySelector('[data-sp-request-age]').textContent;
        return here;
    });
    let moved = old.size > 0;
    old.forEach((row) => row.remove());
    rows.forEach((row, index) => {
        if (state.list.children[index] === row) return;
        moved = true;
        state.list.insertBefore(row, state.list.children[index] || null);
    });
    state.list.hidden = !rows.length;
    return moved;
}

function patchCounts(page) {
    state.box.querySelectorAll('[data-sp-inbox-count]').forEach((count) => {
        const fresh = page.querySelector(`[data-sp-inbox-count="${count.getAttribute('data-sp-inbox-count')}"]`);
        if (fresh) count.textContent = fresh.textContent;
    });
}

/** Put what stands under the list in place; the focus stays on the same link of the pager, or goes to the heading. */
function patchRest(fresh) {
    const rest = state.box.querySelector('[data-sp-inbox-rest]');
    if (rest.innerHTML === fresh.innerHTML) return;
    const had = rest.contains(document.activeElement) ? nameOf(document.activeElement) : null;
    const next = document.importNode(fresh, true);
    rest.replaceWith(next);
    if (had === null) return;
    const same = Array.from(next.querySelectorAll('a, button, select, input')).find((el) => nameOf(el) === had);
    (same || state.box.querySelector('[data-sp-inbox-heading]')).focus({ preventScroll: true });
}

function nameOf(el) {
    return el.getAttribute('aria-label') || el.textContent.trim();
}

/** Where the focus goes when the dialog of request *id* did its work and closed without giving it back. */
function focusAfter(id) {
    if (!id || document.activeElement.closest('main a, main button, main input')) return null;
    const row = document.getElementById(`sp-request-${id}`);
    return { id, action: null, index: row ? Array.from(state.list.children).indexOf(row) : 0 };
}

const refresh = oneAtATime(async (detail) => {
    const page = await readPage(window.location.href, leavePage);
    const list = page && page.querySelector('[data-sp-inbox-list]');
    if (!list) {
        sayRead(false, detail);
        return;
    }
    const focus = focusInList() || focusAfter(detail.id);
    const moved = patchRows(list);
    patchCounts(page);
    patchRest(page.querySelector('[data-sp-inbox-rest]'));
    if (focus) restoreFocus(focus);
    sayRead(true, detail);
    if (moved && !detail.said) sayRequest(requestText('updated'));
});

export function initRequestInbox() {
    state.box = document.querySelector('[data-sp-request-inbox]');
    if (!state.box) return;
    state.list = state.box.querySelector('[data-sp-inbox-list]');
    onRequestChange(refresh, () => true);
}
