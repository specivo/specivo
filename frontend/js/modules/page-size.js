/* Page-size / per-page selectors across listing pages. Each is a plain
   <select> that navigates or swaps on change (CSP-safe, no inline onchange).

   The URLs come from data attributes and option values, so every target is
   rebuilt with sameOriginUrl/pageSize: a value that is not a small positive
   integer, or a base that is not on this origin, does nothing. */
import { pageSize, sameOriginUrl } from '../lib/safe-url';

function go(base, params) {
    var target = sameOriginUrl(base, params);
    if (!target) return;
    var path = spUrl(target);
    var query = path.indexOf('?');
    var destination = new URL(window.location.origin);
    destination.pathname = query === -1 ? path : path.slice(0, query);
    destination.search = query === -1 ? '' : path.slice(query);
    window.location.assign(destination.href);
}

export function initPageSize() {
    /* Pagination page-size select */
    (function () {
        var sel = document.querySelector('[data-pagination-per-page]');
        if (!sel) return;
        sel.addEventListener('change', function () {
            var perPage = pageSize(sel.value);
            if (perPage === null) return;
            /* The base carries the filters but no page: a new size starts at page one. */
            var base = sel.getAttribute('data-base-url') || window.location.pathname;
            go(base, {per_page: perPage});
        });
    })();

    /* Dashboard My Issues page-size select — uses htmx to swap the container */
    (function () {
        document.addEventListener('change', function (e) {
            var sel = e.target.closest('[data-my-issues-per-page]');
            if (!sel) return;
            var limit = pageSize(sel.value);
            if (limit === null) return;
            var container = document.getElementById('my-issues-container');
            if (!container || typeof htmx === 'undefined') return;
            htmx.ajax('GET', spUrl('/partials/dashboard/my-issues/?per_page=' + limit), {target: container, swap: 'innerHTML'});
        });
    })();

    /* Activity per-page selector — saves preference then reloads */
    (function () {
        var sel = document.querySelector('[data-activity-per-page]');
        if (!sel) return;
        sel.addEventListener('change', function () {
            var perPage = pageSize(sel.value);
            if (perPage === null) return;
            spFetch('/api/v1/users/me/preferences/activity-per-page/?per_page=' + perPage, {
                method: 'PATCH',
                headers: {'Content-Type': 'application/json'}
            }).then(function () { window.location.search = ''; });
        });
    })();

    /* Board per-column selector — updates URL query param. Delegated, so it
       also works after a live board swapped its content. */
    (function () {
        document.addEventListener('change', function (e) {
            var sel = e.target.closest && e.target.closest('[data-board-per-col]');
            if (!sel) return;
            var perCol = pageSize(sel.value);
            if (perCol === null) return;
            go(window.location.href, {board_per_col: perCol});
        });
    })();
}
