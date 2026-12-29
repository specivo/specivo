/* The requests of one chat on its page: the mark under a request's first message, and what was suggested.

   Both are read anew after every action and when a live event says that requests of this chat changed
   (_chat_requests.html). A mark goes into the slot of its message ([data-sp-request-slot]); one whose message
   is not in the window comes with that message. The messages themselves are not touched. */

import { errorText, oneAtATime, readPage, readTexts, send } from '../lib/chat-forms';
import { leavePage, onRequestChange, requestText, sayRead } from './request-actions';

const state = { box: null, texts: {} };

const CONTROLS = ['data-sp-suggest-run', 'data-sp-suggestion-do'];

/** Which control has the focus, to find it again in what replaces it. */
function focused() {
    const el = document.activeElement;
    if (!el || !state.box.contains(el)) return null;
    const message = el.closest('.sp-chat-message');
    if (message && el.closest('[data-sp-request-slot]')) return { message: message.id, action: el.getAttribute('data-sp-request-do') };
    return el.closest('[data-sp-chat-suggestions], [data-sp-chat-ask]') ? { suggestion: controlOf(el) } : null;
}

/** A selector of the control *el* among the suggestions; '' for one without a name of its own. */
function controlOf(el) {
    const name = CONTROLS.find((one) => el.hasAttribute(one));
    if (!name) return el.localName === 'summary' ? '[data-sp-chat-ask] summary' : '';
    const row = el.closest('[data-sp-suggestion]');
    return `${row ? `[data-sp-suggestion="${row.getAttribute('data-sp-suggestion')}"] ` : ''}[${name}="${el.getAttribute(name)}"]`;
}

function restore(was) {
    if (!was || (document.activeElement && document.activeElement !== document.body)) return;
    if (was.message) {
        const message = document.getElementById(was.message);
        const button = message && (message.querySelector(`[data-sp-request-do="${was.action}"]`) || message.querySelector('[data-sp-chat-menu-toggle]'));
        if (button) button.focus({ preventScroll: true });
        return;
    }
    const same = was.suggestion && state.box.querySelector(was.suggestion);
    const title = state.box.querySelector('[data-sp-suggestions-title]');
    (same || title || document.getElementById('sp-chat-scroll') || state.box.querySelector('input')).focus({ preventScroll: true });
}

/** Put the children of *fresh* in *old* when they say something else. */
function replaceContent(old, fresh) {
    const same = (html) => html.replace(/\s+/g, ' ').trim();
    const html = fresh ? fresh.innerHTML : '';
    if (same(old.innerHTML) === same(html)) return;
    old.replaceChildren(...(fresh ? Array.from(fresh.childNodes, (node) => document.importNode(node, true)) : []));
}

/** How to get suggestions, with an explanation the reader opened still open. */
function replaceAsk(fresh) {
    const here = state.box.querySelector('[data-sp-chat-ask]');
    const open = Boolean(here.querySelector('details[open]'));
    const details = fresh && fresh.querySelector('details');
    if (details) details.open = open;
    replaceContent(here, fresh);
}

/** Messages asked about in one request; the server takes no more. */
const AT_ONCE = 200;

/** What the server shows of the requests that begin with one of messages *numbers*, and the suggestions. */
async function read(numbers) {
    const page = await readPage(`${state.box.getAttribute('data-page')}requests/?numbers=${numbers.join(',')}`, leavePage);
    return page && page.querySelector('[data-sp-markers]') ? { page, numbers } : null;
}

const refresh = oneAtATime(async (detail) => {
    const shown = Array.from(state.box.querySelectorAll('.sp-chat-message'), (one) => one.getAttribute('data-message'));
    const parts = [];
    for (let at = 0; at === 0 || at < shown.length; at += AT_ONCE) {
        const part = await read(shown.slice(at, at + AT_ONCE));
        if (!part) {
            sayRead(false, detail);
            return;
        }
        parts.push(part);
    }
    const { page } = parts[0];
    const was = focused() || (detail.id && focusOf(detail.id));
    // A message that came in meanwhile was not asked about, and brought its mark along.
    parts.forEach((part) => part.numbers.forEach((number) => {
        const slot = state.box.querySelector(`#p${number} [data-sp-request-slot]`);
        if (slot) replaceContent(slot, part.page.querySelector(`[data-sp-markers] [data-for="${number}"]`));
    }));
    replaceContent(state.box.querySelector('[data-sp-chat-suggestions]'), page.querySelector('[data-sp-chat-suggestions]'));
    replaceAsk(page.querySelector('[data-sp-chat-ask]'));
    restore(was);
    sayRead(true, detail);
});

/** The message of request *id*, read before its mark goes. */
function focusOf(id) {
    const mark = state.box.querySelector(`[data-sp-request="${Number(id)}"]`);
    return mark ? { message: mark.closest('.sp-chat-message').id, action: '' } : null;
}

async function act(button, path, said) {
    if (button.getAttribute('aria-disabled') === 'true') return;
    button.setAttribute('aria-disabled', 'true');
    const result = await send('POST', `${state.box.getAttribute('data-api')}request-suggestions/${path}`);
    button.removeAttribute('aria-disabled');
    document.dispatchEvent(new CustomEvent('sp:request-changed', {
        detail: { said: result.ok ? said : errorText(result, state.texts), error: !result.ok },
    }));
}

export function initChatRequests() {
    state.box = document.querySelector('[data-sp-chat]');
    if (!state.box) return;
    state.texts = readTexts(state.box.querySelector('[data-sp-requests]'));
    state.box.addEventListener('click', (event) => {
        const run = event.target.closest('[data-sp-suggest-run]');
        if (run) {
            act(run, 'run/', requestText('asked'));
            return;
        }
        const decide = event.target.closest('[data-sp-suggestion-do]');
        if (!decide) return;
        const kind = decide.getAttribute('data-sp-suggestion-do');
        const id = decide.closest('[data-sp-suggestion]').getAttribute('data-sp-suggestion');
        act(decide, `${id}/${kind}/`, requestText(kind === 'accept' ? 'accepted' : 'rejected'));
    });
    const number = Number(state.box.getAttribute('data-number'));
    const project = state.box.getAttribute('data-project-id');
    onRequestChange(refresh, (payload) => payload.number === number && String(payload.project_id) === project);
}
