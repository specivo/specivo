/* Moving issue cards between status lanes (pages/issues/_board.html, _board_lane.html).

   A card the reader may move carries data-issue-key, data-lock-version and
   data-allowed (the status ids the workflow lets this reader move it to; the
   server renders them). It moves:

   - by dragging it onto another lane: pointer events, so mouse, pen and
     touch work alike (on touch, press and hold to pick the card up, so a
     swipe still scrolls the board); allowed lanes are outlined, the others
     dimmed and refusing the drop;
   - from its "Move to…" button: a menu of the allowed lanes, for keyboard
     and screen reader users.

   The move goes through the normal issue update (PATCH /api/v1/issues/<key>/
   with the status and lock_version), which records the journal, notifies,
   fires webhooks and publishes the live event; the server checks the
   workflow again. The card moves at once and goes back when the server
   refuses, with a message that says why. A status that needs fields the
   issue lacks opens the edit form with that status chosen. After a move the
   live board (liveBoard) refetches, so counts, pagers and lanes are the
   server's; while a card is being dragged the live board holds its
   refreshes back as soon as the pointer is pressed.

   Delegated listeners only, no inline handlers (ADR 0001). */

var HOLD_MS = 350;           // touch: press and hold this long to pick a card up
var MOVE_PX = 6;             // mouse: move this far before a press becomes a drag
var TOUCH_SLOP_PX = 10;      // touch: moving more than this before the hold scrolls instead
var TOAST_MS = 6000;
var EDGE_PX = 48;            // auto-scroll the board within this distance of its edges

var press = null;   // {item, card, board, x, y, pointerId, type, timer}
var drag = null;    // {item, card, board, ghost, dx, dy, origin, next, over, allowed, statusId}
var suppressClick = false;
var openMenu = null;
var refocus = null;  // issue id whose move button gets the focus back after a refresh

function boardOf(el) {
    return el && el.closest ? el.closest('.sp-live-board[data-dnd]') : null;
}

function i18n(board) {
    if (!board._dndI18n) {
        try {
            board._dndI18n = JSON.parse(board.getAttribute('data-dnd-i18n') || '{}');
        } catch (_e) {
            board._dndI18n = {};
        }
    }
    return board._dndI18n;
}

/** *pattern* with %(name)s filled in from *values* (texts come translated from the server). */
export function fill(pattern, values) {
    return String(pattern || '').replace(/%\(([a-z]+)\)s/g, function (_m, name) {
        return values[name] !== undefined ? String(values[name]) : '';
    });
}

/** The status ids a card may move to. */
export function allowedOf(card) {
    var raw = card.getAttribute('data-allowed') || '';
    return raw.split(',').filter(function (s) { return /^[0-9]+$/.test(s); });
}

function laneOf(el) {
    return el && el.closest ? el.closest('.kanban-column[data-status-id]') : null;
}

function laneName(lane) {
    return lane ? lane.getAttribute('aria-label') || '' : '';
}

function laneById(board, statusId) {
    return board.querySelector('.kanban-column[data-status-id="' + String(statusId).replace(/[^0-9]/g, '') + '"]');
}

function announce(board, text) {
    var region = board.querySelector('[data-lane-announce]');
    if (region) region.textContent = text;
}

function toast(board, text) {
    var el = board.querySelector('[data-dnd-toast]');
    if (!el) return;
    el.textContent = text;
    el.hidden = false;
    clearTimeout(el._timer);
    el._timer = setTimeout(function () { el.hidden = true; }, TOAST_MS);
}

function emit(board, name, detail) {
    board.dispatchEvent(new CustomEvent(name, {detail: detail || {}}));
}

function setCount(lane, delta) {
    var count = lane && lane.querySelector('.kanban-count');
    if (!count) return;
    var value = (parseInt(count.textContent, 10) || 0) + delta;
    count.textContent = String(Math.max(0, value));
}

// -- moving ------------------------------------------------------------------

/** Move the card's item to the top of *lane* at once; returns how to put it back. */
function placeOptimistically(item, lane) {
    var from = laneOf(item);
    var origin = {parent: item.parentNode, next: item.nextSibling, from: from};
    var cards = lane.querySelector('.kanban-cards');
    var empty = cards.querySelector('.kanban-empty');
    if (empty) empty.hidden = true;
    cards.insertBefore(item, cards.firstChild);
    setCount(from, -1);
    setCount(lane, 1);
    origin.empty = empty;
    return origin;
}

function putBack(item, origin, lane) {
    origin.parent.insertBefore(item, origin.next && origin.next.parentNode === origin.parent ? origin.next : null);
    setCount(lane, -1);
    setCount(origin.from, 1);
    if (origin.empty && !lane.querySelector('.kanban-item')) origin.empty.hidden = false;
}

function setBusy(item, busy) {
    var button = item.querySelector('.kanban-move-btn');
    if (busy) {
        item.setAttribute('data-moving', '1');
        if (button) button.setAttribute('aria-disabled', 'true');
    } else {
        item.removeAttribute('data-moving');
        if (button) button.removeAttribute('aria-disabled');
    }
}

function firstError(body) {
    var errors = body && Array.isArray(body.errors) ? body.errors : [];
    return errors[0] || {};
}

/** The message key (into data-dnd-i18n) for a refused update. */
export function refusalKey(status, code) {
    if (status === 409) return 'conflict';
    if (status === 404) return 'gone';
    if (status === 403) return 'forbidden';
    if (code === 'workflow_field_required') return 'required';
    if (code === 'workflow_transition_denied') return 'denied';
    return 'failed';
}

async function moveCard(board, item, lane) {
    var card = item.querySelector('.kanban-card');
    var key = card.getAttribute('data-issue-key');
    var issueId = card.getAttribute('data-issue-id');
    var statusId = lane.getAttribute('data-status-id');
    var texts = i18n(board);
    var values = {key: key, status: laneName(lane)};
    if (item.hasAttribute('data-moving')) return;
    setBusy(item, true);
    var origin = placeOptimistically(item, lane);
    emit(board, 'sp-board-move', {issueId: issueId, phase: 'start'});

    var res;
    var body = null;
    try {
        res = await spFetch('/api/v1/issues/' + encodeURIComponent(key) + '/', {
            method: 'PATCH',
            credentials: 'same-origin',
            headers: {'Content-Type': 'application/json', Accept: 'application/json'},
            body: JSON.stringify({
                status_id: parseInt(statusId, 10),
                lock_version: parseInt(card.getAttribute('data-lock-version'), 10),
            }),
        });
        try { body = await res.json(); } catch (_e) { body = null; }
    } catch (_e) {
        res = null;
    }

    if (res && res.ok) {
        if (body && body.lock_version !== undefined) card.setAttribute('data-lock-version', String(body.lock_version));
        // The lanes it may go to now depend on the new status: the refresh brings them.
        card.setAttribute('data-allowed', '');
        setBusy(item, false);
        announce(board, fill(texts.moved, values));
        emit(board, 'sp-board-move', {issueId: issueId, phase: 'done', ok: true});
        return;
    }

    putBack(item, origin, lane);
    setBusy(item, false);
    refocus = null;
    var key2 = refusalKey(res ? res.status : 0, firstError(body).code);
    emit(board, 'sp-board-move', {issueId: issueId, phase: 'done', ok: false, refresh: key2 === 'conflict' || key2 === 'gone'});
    // The toast is an alert: screen readers hear it there, not twice.
    toast(board, fill(texts[key2], values));
    if (key2 === 'required') {
        window.location.assign(spUrl('/issue/' + encodeURIComponent(key) + '/edit/?status_id=' + encodeURIComponent(statusId)));
    }
}

// -- dragging ----------------------------------------------------------------

function markLanes(board, allowed, fromLane) {
    board.querySelectorAll('.kanban-column[data-status-id]').forEach(function (lane) {
        if (lane === fromLane) return;
        var ok = allowed.indexOf(lane.getAttribute('data-status-id')) >= 0;
        lane.classList.add(ok ? 'sp-lane-drop-ok' : 'sp-lane-drop-no');
        if (!ok) lane.setAttribute('aria-disabled', 'true');
    });
}

function clearLanes(board) {
    board.querySelectorAll('.sp-lane-drop-ok, .sp-lane-drop-no, .sp-lane-drop-over').forEach(function (lane) {
        lane.classList.remove('sp-lane-drop-ok', 'sp-lane-drop-no', 'sp-lane-drop-over');
        lane.removeAttribute('aria-disabled');
    });
}

function startDrag(p, x, y) {
    var board = p.board;
    var rect = p.card.getBoundingClientRect();
    var ghost = p.card.cloneNode(true);
    ghost.classList.add('sp-dnd-ghost');
    ghost.removeAttribute('href');
    ghost.setAttribute('aria-hidden', 'true');
    ghost.style.width = rect.width + 'px';
    ghost.style.left = rect.left + 'px';
    ghost.style.top = rect.top + 'px';
    document.body.appendChild(ghost);
    p.item.classList.add('sp-dnd-source');
    try { p.card.setPointerCapture(p.pointerId); } catch (_e) { /* a synthetic or ended pointer */ }
    var scroller = board.querySelector('.kanban-board');
    if (scroller) scroller.style.scrollBehavior = 'auto';
    document.documentElement.classList.add('sp-dnd-active');
    var allowed = allowedOf(p.card);
    drag = {
        item: p.item, card: p.card, board: board, ghost: ghost,
        dx: x - rect.left, dy: y - rect.top, allowed: allowed, from: laneOf(p.item), over: null,
        pointerId: p.pointerId, pointerType: p.type,
    };
    markLanes(board, allowed, drag.from);
    announce(board, fill(i18n(board).picked, {key: p.card.getAttribute('data-issue-key')}));
    if (navigator.vibrate && p.type === 'touch') navigator.vibrate(10);
}

function laneUnder(x, y) {
    var el = document.elementFromPoint(x, y);
    return laneOf(el);
}

function autoScroll(board, x) {
    var scroller = board.querySelector('.kanban-board');
    if (!scroller) return;
    var r = scroller.getBoundingClientRect();
    if (x < r.left + EDGE_PX) scroller.scrollLeft -= 16;
    else if (x > r.right - EDGE_PX) scroller.scrollLeft += 16;
}

function moveDrag(x, y) {
    drag.ghost.style.left = (x - drag.dx) + 'px';
    drag.ghost.style.top = (y - drag.dy) + 'px';
    autoScroll(drag.board, x);
    var lane = laneUnder(x, y);
    var ok = lane && lane !== drag.from && drag.allowed.indexOf(lane.getAttribute('data-status-id')) >= 0;
    var target = ok ? lane : null;
    if (target !== drag.over) {
        if (drag.over) drag.over.classList.remove('sp-lane-drop-over');
        if (target) target.classList.add('sp-lane-drop-over');
        drag.over = target;
    }
}

function endDrag(commit) {
    var d = drag;
    drag = null;
    try { d.card.releasePointerCapture(d.pointerId); } catch (_e) { /* already released */ }
    var scroller = d.board.querySelector('.kanban-board');
    if (scroller) scroller.style.scrollBehavior = '';
    d.ghost.remove();
    d.item.classList.remove('sp-dnd-source');
    document.documentElement.classList.remove('sp-dnd-active');
    clearLanes(d.board);
    // The click that ends a drag must not open the card (cleared by that click or the next press).
    suppressClick = true;
    emit(d.board, 'sp-board-drag', {active: false, pointerType: d.pointerType});
    if (commit && d.over) {
        moveCard(d.board, d.item, d.over);
    } else {
        announce(d.board, i18n(d.board).cancelled || '');
    }
}

function cancelPress() {
    if (!press) return;
    var p = press;
    press = null;
    clearTimeout(p.timer);
    emit(p.board, 'sp-board-drag', {active: false, pointerType: p.type});
}

function cancelGesture() {
    if (drag) {
        endDrag(false);
        return true;
    }
    if (!press) return false;
    cancelPress();
    return true;
}

function onPointerDown(e) {
    if (!e.isPrimary || e.button !== 0 || drag) return;
    if (press && e.pointerId !== press.pointerId) return;
    cancelPress();
    suppressClick = false;
    var card = e.target.closest && e.target.closest('.kanban-card-movable');
    var board = boardOf(card);
    if (!card || !board || !allowedOf(card).length) return;
    if (card.closest('[data-moving]')) return;
    if (openMenu) dismissMenu(false);
    press = {item: card.closest('.kanban-item'), card: card, board: board, x: e.clientX, y: e.clientY,
        pointerId: e.pointerId, type: e.pointerType, timer: null};
    emit(board, 'sp-board-drag', {active: true, pointerType: e.pointerType});
    if (e.pointerType === 'touch') {
        var p = press;
        p.timer = setTimeout(function () {
            if (press !== p) return;
            press = null;
            startDrag(p, p.x, p.y);
        }, HOLD_MS);
    }
}

function onPointerMove(e) {
    if (drag) {
        if (e.pointerId !== drag.pointerId) return;
        e.preventDefault();
        moveDrag(e.clientX, e.clientY);
        return;
    }
    if (!press || e.pointerId !== press.pointerId) return;
    var dist = Math.abs(e.clientX - press.x) + Math.abs(e.clientY - press.y);
    if (press.type === 'touch') {
        if (dist > TOUCH_SLOP_PX) cancelPress();  // a swipe: let the board scroll
        else { press.x = e.clientX; press.y = e.clientY; }
        return;
    }
    if (!(e.buttons & 1)) {
        cancelPress();
        return;
    }
    if (dist >= MOVE_PX) {
        var p = press;
        press = null;
        startDrag(p, p.x, p.y);
        moveDrag(e.clientX, e.clientY);
    }
}

function onPointerUp(e) {
    if (drag && e.pointerId === drag.pointerId) {
        moveDrag(e.clientX, e.clientY);
        endDrag(true);
        return;
    }
    if (press && e.pointerId === press.pointerId) cancelPress();
}

function onPointerCancel(e) {
    if (drag && e.pointerId === drag.pointerId) endDrag(false);
    else if (press && e.pointerId === press.pointerId) cancelPress();
}

// -- the "Move to…" menu -----------------------------------------------------

function closeMenu(restoreFocus) {
    if (!openMenu) return;
    var m = openMenu;
    openMenu = null;
    m.menu.remove();
    m.button.setAttribute('aria-expanded', 'false');
    if (restoreFocus) m.button.focus();
}

function showMenu(button) {
    var item = button.closest('.kanban-item');
    var board = boardOf(button);
    var card = item && item.querySelector('.kanban-card');
    if (!board || !card || item.hasAttribute('data-moving')) return;
    closeMenu(false);
    var texts = i18n(board);
    var key = card.getAttribute('data-issue-key');
    var menu = document.createElement('div');
    menu.className = 'sp-dnd-menu';
    menu.setAttribute('role', 'menu');
    var title = document.createElement('div');
    title.className = 'sp-dnd-menu-title';
    title.setAttribute('role', 'presentation');
    title.id = 'sp-dnd-menu-title-' + card.getAttribute('data-issue-id');
    title.textContent = fill(texts.menu, {key: key});
    menu.setAttribute('aria-labelledby', title.id);
    menu.appendChild(title);
    var allowed = allowedOf(card);
    var from = laneOf(item);
    allowed.forEach(function (sid) {
        var lane = laneById(board, sid);
        if (!lane || lane === from) return;
        var option = document.createElement('button');
        option.type = 'button';
        option.setAttribute('role', 'menuitem');
        option.setAttribute('data-move-to', sid);
        option.textContent = laneName(lane);
        menu.appendChild(option);
    });
    if (!menu.querySelector('[data-move-to]')) {
        var none = document.createElement('div');
        none.className = 'sp-dnd-menu-title';
        none.setAttribute('role', 'presentation');
        none.textContent = texts.none || '';
        menu.appendChild(none);
    }
    item.appendChild(menu);
    button.setAttribute('aria-expanded', 'true');
    openMenu = {menu: menu, button: button, item: item, board: board};
    emit(board, 'sp-board-drag', {active: true});
    var first = menu.querySelector('[data-move-to]');
    if (first) first.focus();
}

function menuItems() {
    return openMenu ? Array.prototype.slice.call(openMenu.menu.querySelectorAll('[data-move-to]')) : [];
}

function dismissMenu(restoreFocus) {
    var board = openMenu.board;
    closeMenu(restoreFocus);
    emit(board, 'sp-board-drag', {active: false});
}

function pickOption(option) {
    var m = openMenu;
    var lane = laneById(m.board, option.getAttribute('data-move-to'));
    refocus = m.item.querySelector('.kanban-card').getAttribute('data-issue-id');
    dismissMenu(false);
    if (lane) moveCard(m.board, m.item, lane);
    var again = m.item.querySelector('.kanban-move-btn');
    if (again) again.focus();
}

function onClick(e) {
    var target = e.target.closest ? e.target : null;
    if (!target) return;
    if (suppressClick && target.closest('.kanban-card')) {
        e.preventDefault();
        e.stopPropagation();
        suppressClick = false;
        return;
    }
    var button = target.closest('.kanban-move-btn');
    if (button && boardOf(button)) {
        e.preventDefault();
        if (openMenu && openMenu.button === button) dismissMenu(true);
        else showMenu(button);
        return;
    }
    var option = target.closest('[data-move-to]');
    if (option && openMenu && openMenu.menu.contains(option)) {
        pickOption(option);
        return;
    }
    if (openMenu && !openMenu.menu.contains(target)) dismissMenu(false);
}

function onKeyDown(e) {
    if (e.key === 'Escape' && cancelGesture()) return;
    if (!openMenu) return;
    var items = menuItems();
    var at = items.indexOf(document.activeElement);
    if (e.key === 'Escape' || e.key === 'Tab') {
        // Back on the button: Escape stays there, Tab moves on from it.
        if (e.key === 'Escape') e.preventDefault();
        dismissMenu(true);
    } else if (e.key === 'ArrowDown' && items.length) {
        e.preventDefault();
        items[(at + 1) % items.length].focus();
    } else if (e.key === 'ArrowUp' && items.length) {
        e.preventDefault();
        items[(at - 1 + items.length) % items.length].focus();
    } else if (e.key === 'Home' && items.length) {
        e.preventDefault();
        items[0].focus();
    } else if (e.key === 'End' && items.length) {
        e.preventDefault();
        items[items.length - 1].focus();
    }
}

/** After the live board swapped its content: give the focus back to the moved card's button. */
function onSwapped(e) {
    if (!refocus) return;
    var board = e.currentTarget || e.target;
    var id = refocus.replace(/[^0-9]/g, '');
    refocus = null;
    var card = board.querySelector('.kanban-card[data-issue-id="' + id + '"]');
    var target = card && card.parentNode.querySelector('.kanban-move-btn');
    if (target) target.focus({preventScroll: true});
}

export function initBoardDnd() {
    document.addEventListener('pointerdown', onPointerDown);
    document.addEventListener('pointermove', onPointerMove, {passive: false});
    document.addEventListener('pointerup', onPointerUp);
    document.addEventListener('pointercancel', onPointerCancel);
    document.addEventListener('lostpointercapture', function (e) {
        if (drag && e.pointerId === drag.pointerId) endDrag(false);
    });
    window.addEventListener('blur', cancelGesture);
    document.addEventListener('click', onClick, true);
    document.addEventListener('keydown', onKeyDown);
    // While a card is held on touch, the page must not scroll under it.
    document.addEventListener('touchmove', function (e) { if (drag) e.preventDefault(); }, {passive: false});
    document.addEventListener('contextmenu', function (e) {
        if ((press || drag) && e.target.closest && e.target.closest('.kanban-card-movable')) e.preventDefault();
    });
    // A dragged link must not start the browser's own link drag.
    document.addEventListener('dragstart', function (e) {
        if (e.target.closest && e.target.closest('.kanban-card-movable')) e.preventDefault();
    });
    document.querySelectorAll('.sp-live-board[data-dnd]').forEach(function (board) {
        board.addEventListener('sp-board-swapped', onSwapped);
    });
}
