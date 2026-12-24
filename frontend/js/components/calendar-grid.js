/* calendarGrid: the month grid's keyboard model and the grids' day popover (pages/calendar/_month.html,
   _week.html; the week has the popover only, its columns are not a grid).

   The grid is one tab stop: the selected day's cell (tabindex 0, set by the server). On init the
   links inside the cells leave the tab order, so Tab moves past the grid; the items stay
   reachable through the day's list. Keys on a cell:
   - arrow keys move a day or a week (rows are weeks), Home and End to the row's first and last
     day, Page Up and Page Down by four weeks (the edge of the grid stops them);
   - Enter or Space opens the day's list: in a popover at desktop widths, as the selected day under
     the grid (a boosted link, the page's own navigation) at 768px and below or when the day is empty.
   "+N more" opens the same popover, and so does the hour grid's "+N" (overlapping meetings past three
   lanes); a day column marked data-sp-cal-pop-at="trigger" places it at the link pressed. The
   popover is a non-modal dialog: Escape, its Close button, a click outside it or the focus leaving
   it close it, and the focus goes back to the day's cell (the "+N more" or "+N" link in the week;
   not after a click elsewhere).
   The page does not carry each day's list: on opening, the popover asks the day's own URL (the
   href of its "+N more" or day link, or the cell's data-sp-cal-list) with HX-Target sp-cal-pop-body, which answers that day's
   list alone (_daylist.html), and imports its <ul> (DOMParser, no innerHTML). "Loading…" stands
   in meanwhile; an answer that comes after the popover closed or moved to another day is dropped.
   The live region #sp-cal-status then says the day's count, "Nothing scheduled", or the error
   (which also links to the day, the no-JavaScript path). Tab past the last link or Shift+Tab
   from the title closes the popover and gives the focus back to its opener, so the reader keeps
   their place (the popover sits after the days in the page). Ctrl, Cmd, Shift and middle clicks
   on "+N more" are left to the browser (a new tab).
   Without JavaScript the cells' links are plain links and nothing here runs. */

const NARROW = '(max-width: 768px)';
import { announce } from '../lib/calendar-status';

const MOVES = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7, PageUp: -28, PageDown: 28 };
const POPOVER_ID = 'sp-cal-pop-body';
const DAY = '[data-sp-cal-day]';

function note(text) {
    const p = document.createElement('p');
    p.className = 'sp-cal-pop-note';
    p.textContent = text || '';
    return p;
}

/* The error note, with a link to the day's own page (its list is there without JavaScript). */
function failed(pop, href) {
    const p = note(`${pop.getAttribute('data-error') || ''} `);
    const link = document.createElement('a');
    link.href = href;
    link.textContent = pop.getAttribute('data-open') || '';
    p.appendChild(link);
    return p;
}

/* The day's list in an answer of _daylist.html: { list, count } with list null when the day has none;
   null when the answer is not that day's list (a login page after the session ran out, say). */
function dayList(html, iso) {
    const doc = new DOMParser().parseFromString(html, 'text/html');
    const section = doc.querySelector(`[data-testid="cal-daylist"][data-date="${iso}"]`);
    if (!section) return null;
    const list = section.querySelector('.sp-cal-list');
    const count = section.querySelector('.sp-cal-count');
    return {
        list: list ? document.importNode(list, true) : null,
        count: count ? count.textContent.trim() : '',
    };
}

function focusables(root) {
    return Array.from(root.querySelectorAll('#sp-cal-pop-h, a[href], button:not([disabled])'));
}

function isoShift(iso, days) {
    const [year, month, day] = iso.split('-').map(Number);
    const moved = new Date(Date.UTC(year, month - 1, day + days));
    return moved.toISOString().slice(0, 10);
}

export function calendarGrid() {
    return {
        opener: null,
        cell: null,
        trigger: null,
        loading: null,

        init() {
            // A press anywhere outside the popover closes it (the grid's own click handler only sees the grid).
            this.onOutside = (event) => {
                if (this.isOpen() && !this.$refs.pop.contains(event.target)) this.close(false);
            };
            // htmx keeps a copy of the page for Back: never with the popover open.
            this.onHistorySave = () => {
                if (this.isOpen()) this.close(false);
            };
            document.addEventListener('pointerdown', this.onOutside, true);
            document.body.addEventListener('htmx:beforeHistorySave', this.onHistorySave);
            this.$el.querySelectorAll('[role="gridcell"] a').forEach((link) => link.setAttribute('tabindex', '-1'));
            const cells = this.cells();
            // A day with items opens the popover with Enter: the cell (which has the focus) tells its state.
            cells.filter((cell) => cell.getAttribute('data-count') !== '0')
                .forEach((cell) => cell.setAttribute('aria-expanded', 'false'));
            if (cells.length && !cells.some((cell) => cell.getAttribute('tabindex') === '0')) {
                cells[0].setAttribute('tabindex', '0');
            }
        },

        destroy() {
            if (this.loading) this.loading.abort();
            document.removeEventListener('pointerdown', this.onOutside, true);
            document.body.removeEventListener('htmx:beforeHistorySave', this.onHistorySave);
        },

        cells() {
            return Array.from(this.$el.querySelectorAll('[role="gridcell"]'));
        },

        cellOf(iso) {
            return this.$el.querySelector(`[role="gridcell"][data-date="${iso}"]`);
        },

        moveTo(cell) {
            if (!cell) return;
            this.cells().forEach((other) => other.setAttribute('tabindex', other === cell ? '0' : '-1'));
            cell.focus();
        },

        target(cell, key) {
            const iso = cell.getAttribute('data-date');
            if (key in MOVES) return this.cellOf(isoShift(iso, MOVES[key]));
            const row = Array.from(cell.parentElement.querySelectorAll('[role="gridcell"]'));
            if (key === 'Home') return row[0];
            if (key === 'End') return row[row.length - 1];
            return null;
        },

        onKey(event) {
            if (this.isOpen() && this.onPopKey(event)) return;
            const cell = event.target.closest && event.target.closest('[role="gridcell"]');
            if (!cell || event.target !== cell || event.altKey || event.ctrlKey || event.metaKey) return;
            if (event.key === 'Enter' || event.key === ' ') {
                event.preventDefault();
                this.openDay(cell);
                return;
            }
            if (event.key in MOVES || event.key === 'Home' || event.key === 'End') {
                event.preventDefault();
                this.moveTo(this.target(cell, event.key));
            }
        },

        /* Keys while the popover is open: Escape closes it; Tab out of its ends goes back to its opener (the
           next Tab moves on from there). True when the key was the popover's. */
        onPopKey(event) {
            if (event.key === 'Escape') {
                event.preventDefault();
                this.close();
                return true;
            }
            if (event.key !== 'Tab' || !this.$refs.pop.contains(event.target)) return false;
            const items = focusables(this.$refs.pop);
            const edge = event.shiftKey ? items[0] : items[items.length - 1];
            if (event.target === edge) {
                event.preventDefault();
                this.close();
            }
            return true;
        },

        onClick(event) {
            const pop = this.$refs.pop;
            if (this.isOpen() && !pop.contains(event.target)) this.close(false);
            const more = event.target.closest && event.target.closest('[data-sp-cal-more]');
            if (!more || window.matchMedia(NARROW).matches) return;
            // A new tab or window: the browser's own.
            if (event.ctrlKey || event.metaKey || event.shiftKey || event.button !== 0) return;
            // Before htmx's own listener on the link: show the popover instead of selecting the day.
            event.preventDefault();
            event.stopPropagation();
            this.open(more.closest(DAY), more);
        },

        onFocusOut(event) {
            const pop = this.$refs.pop;
            const next = event.relatedTarget;
            // No next element: the focus went to the page itself (a click on plain text), also outside.
            if (this.isOpen() && pop.contains(event.target) && !(next && pop.contains(next))) this.close(false);
        },

        openDay(cell) {
            const empty = cell.getAttribute('data-count') === '0';
            // At phone widths, or for a day with nothing on it, Enter selects the day (its list under the grid).
            if (empty || window.matchMedia(NARROW).matches) {
                const link = cell.querySelector('[data-sp-cal-select]');
                if (link) link.click();
                return;
            }
            this.open(cell);
        },

        isOpen() {
            return !this.$refs.pop.hidden;
        },

        open(cell, trigger = null) {
            if (!cell) return;
            const iso = cell.getAttribute('data-date');
            const link = trigger || cell.querySelector('[data-sp-cal-select]');
            if (!link) return;
            const { pop, popTitle, popBody } = this.$refs;
            if (this.isOpen()) this.close(false);
            popTitle.textContent = cell.getAttribute('data-title') || '';
            popBody.setAttribute('aria-busy', 'true');
            popBody.replaceChildren(note(pop.getAttribute('data-loading')));
            pop.hidden = false;
            this.trigger = trigger;
            this.expanded(cell, true);
            this.place(pop, trigger && cell.getAttribute('data-sp-cal-pop-at') === 'trigger' ? trigger : cell);
            this.cell = cell;
            // In the month the cell keeps the keyboard; in the week the focus goes back to "+N more".
            const inGrid = cell.getAttribute('role') === 'gridcell';
            this.opener = inGrid ? cell : link;
            if (inGrid) this.moveTo(cell);
            popTitle.focus();
            // The month's first day asks its week for the list (data-sp-cal-list, see _month.html).
            this.load(cell.getAttribute('data-sp-cal-list') || link.href, iso);
        },

        async load(href, iso) {
            const { pop, popBody } = this.$refs;
            const controller = new AbortController();
            this.loading = controller;
            const url = new URL(href, window.location.href);
            url.hash = '';
            let found = null;
            try {
                const response = await fetch(url, {
                    credentials: 'same-origin',
                    headers: { 'HX-Request': 'true', 'HX-Target': POPOVER_ID },
                    signal: controller.signal,
                });
                // A redirect is the login page (the session ran out), not the day.
                if (response.ok && !response.redirected) found = dayList(await response.text(), iso);
            } catch {
                found = null;
            }
            if (controller.signal.aborted || this.loading !== controller) return;
            this.loading = null;
            popBody.removeAttribute('aria-busy');
            if (!found) {
                popBody.replaceChildren(failed(pop, url.href));
                announce(pop.getAttribute('data-error'));
            } else if (!found.list) {
                popBody.replaceChildren(note(pop.getAttribute('data-empty')));
                announce(pop.getAttribute('data-empty'));
            } else {
                popBody.replaceChildren(found.list);
                announce(found.count);
            }
        },

        /* aria-expanded on the "+N" pressed (a day of the hour grid may have several), else the day's "+N more". */
        expanded(cell, open) {
            const value = open ? 'true' : 'false';
            const pressed = this.trigger && this.trigger.hasAttribute('data-sp-cal-more');
            const more = pressed ? this.trigger : cell.querySelector('[data-sp-cal-more]');
            if (more) more.setAttribute('aria-expanded', value);
            if (cell.hasAttribute('aria-expanded')) cell.setAttribute('aria-expanded', value);
        },

        place(pop, cell) {
            const box = this.$el.getBoundingClientRect();
            const at = cell.getBoundingClientRect();
            const width = pop.offsetWidth;
            const left = Math.min(Math.max(at.left - box.left, 0), Math.max(box.width - width, 0));
            pop.style.left = `${left}px`;
            pop.style.top = `${at.top - box.top + 4}px`;
        },

        close(refocus = true) {
            const { pop, popBody } = this.$refs;
            if (this.loading) this.loading.abort();
            this.loading = null;
            pop.hidden = true;
            popBody.replaceChildren();
            popBody.removeAttribute('aria-busy');
            if (this.cell) this.expanded(this.cell, false);
            this.cell = null;
            this.trigger = null;
            const opener = this.opener;
            this.opener = null;
            if (refocus && opener && opener.isConnected) opener.focus();
        },
    };
}
