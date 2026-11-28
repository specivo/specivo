/* Board lanes that page in place (pages/issues/_board_lane.html).

   A lane's pager links carry hx-get to the lane endpoint and swap the lane
   (htmx, outerHTML); the page URL never changes. After the swap this keeps
   the keyboard where it was, on the same pager button of the new lane (or
   its neighbour when that one is gone), and reads out the lane's new range
   ("Showing 21–30 of 170") in the board's polite live region. A failed
   request (rate limit, network) leaves the lane as it was and says so.

   No inline handlers: delegated htmx events only (ADR 0001). */

var pending = null;  // {elt, statusId, dir, refocus} of the lane request in flight

function laneOf(el) {
    return el && el.closest ? el.closest('.kanban-column[data-status-id]') : null;
}

function isLaneNav(el) {
    return !!(el && el.hasAttribute && el.hasAttribute('data-lane-nav'));
}

function announceRegion(from) {
    var board = from && from.closest ? from.closest('.sp-live-board') : null;
    return board ? board.querySelector('[data-lane-announce]') : document.querySelector('[data-lane-announce]');
}

/** Where the focus goes in the new lane: the same pager button, a neighbour, else the lane itself. */
export function focusTarget(lane, dir) {
    var order = {first: ['first', 'next'], prev: ['prev', 'next', 'first'], next: ['next', 'prev', 'last'], last: ['last', 'prev']};
    var tries = order[dir] || [];
    for (var i = 0; i < tries.length; i++) {
        var btn = lane.querySelector('[data-lane-nav="' + tries[i] + '"]');
        if (btn) return btn;
    }
    return lane;
}

function failed(e) {
    var elt = e.detail && e.detail.elt;
    if (!isLaneNav(elt) || !pending || pending.elt !== elt) return;
    var region = announceRegion(elt);
    if (region) region.textContent = region.getAttribute('data-lane-error') || '';
    pending = null;
}

export function initBoardLanes() {
    document.addEventListener('htmx:beforeRequest', function (e) {
        var elt = e.detail && e.detail.elt;
        if (!isLaneNav(elt)) return;
        var lane = laneOf(elt);
        if (!lane) return;
        pending = {
            elt: elt,
            statusId: lane.getAttribute('data-status-id'),
            dir: elt.getAttribute('data-lane-nav'),
            refocus: lane.contains(document.activeElement),
        };
    });

    // Only a lane comes back from the lane endpoint: an error page (a rate limit note
    // htmx-behaviors would force in) must not take the lane's place.
    document.addEventListener('htmx:beforeSwap', function (e) {
        var d = e.detail || {};
        if (isLaneNav(d.elt) && d.xhr && (d.xhr.status < 200 || d.xhr.status >= 300)) d.shouldSwap = false;
    });

    document.addEventListener('htmx:afterRequest', function (e) {
        if (e.detail && !e.detail.successful) failed(e);
    });
    document.addEventListener('htmx:sendError', failed);
    document.addEventListener('htmx:timeout', failed);

    document.addEventListener('htmx:afterSettle', function (e) {
        var cfg = e.detail && e.detail.requestConfig;
        if (!pending || !cfg || cfg.elt !== pending.elt) return;
        var info = pending;
        pending = null;
        var id = String(info.statusId).replace(/[^0-9]/g, '');
        var lane = document.querySelector('.kanban-column[data-status-id="' + id + '"]');
        if (!lane) return;
        if (info.refocus) {
            var target = focusTarget(lane, info.dir);
            if (target === lane) lane.setAttribute('tabindex', '-1');
            target.focus({preventScroll: true});
        }
        var region = announceRegion(lane);
        if (region) region.textContent = lane.getAttribute('data-lane-range') || '';
    });
}
