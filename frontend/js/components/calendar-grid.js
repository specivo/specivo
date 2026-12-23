/* calendarGrid: the month grid's keyboard model and the grids' day popover (pages/calendar/_month.html,
   _week.html; the week has the popover only, its columns are not a grid).

   The grid is one tab stop: the selected day's cell (tabindex 0, set by the server). On init the
   links inside the cells leave the tab order, so Tab moves past the grid; the items stay
   reachable through the day's list. Keys on a cell:
   - arrow keys move a day or a week (rows are weeks), Home and End to the row's first and last
     day, Page Up and Page Down by four weeks (the edge of the grid stops them);
   - Enter or Space opens the day's list: in a popover at desktop widths, as the selected day under
     the grid (a boosted link, the page's own navigation) at 768px and below or when the day is empty.
   "+N more" opens the same popover. The popover is a non-modal dialog: Escape, its Close button,
   a click outside it or the focus leaving it close it, and the focus goes back to the day's cell
   (the "+N more" link in the week; not after a click elsewhere).
   The page does not carry each day's list: on opening, the popover asks the day's own URL (the
   href of its "+N more" or day link) with HX-Target sp-cal-pop-body, which answers that day's
   list alone (_daylist.html), and imports its <ul> (DOMParser, no innerHTML). "Loading…" stands
   in meanwhile; an answer that comes after the popover closed or moved to another day is dropped.
   Without JavaScript the cells' links are plain links and nothing here runs. */

const NARROW = '(max-width: 768px)';
const MOVES = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7, PageUp: -28, PageDown: 28 };
const POPOVER_ID = 'sp-cal-pop-body';
const DAY = '[data-sp-cal-day]';

function note(text) {
    const p = document.createElement('p');
    p.className = 'sp-cal-pop-note';
    p.textContent = text || '';
    return p;
}

/* The day's list in an answer of _daylist.html, imported into this document; null when the day has none. */
function dayList(html, iso) {
    const doc = new DOMParser().parseFromString(html, 'text/html');
    const list = doc.querySelector(`[data-testid="cal-daylist"][data-date="${iso}"] .sp-cal-list`);
    return list ? document.importNode(list, true) : null;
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
            if (cells.length && !cells.some((cell) => cell.getAttribute('tabindex') === '0')) {
                cells[0].setAttribute('tabindex', '0');
            }
        },

        destroy() {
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
            if (event.key === 'Escape' && this.isOpen()) {
                event.preventDefault();
                this.close();
                return;
            }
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

        onClick(event) {
            const pop = this.$refs.pop;
            if (this.isOpen() && !pop.contains(event.target)) this.close(false);
            const more = event.target.closest && event.target.closest('[data-sp-cal-more]');
            if (!more || window.matchMedia(NARROW).matches) return;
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
            this.expanded(cell, true);
            this.place(pop, cell);
            this.cell = cell;
            // In the month the cell keeps the keyboard; in the week the focus goes back to "+N more".
            const inGrid = cell.getAttribute('role') === 'gridcell';
            this.opener = inGrid ? cell : link;
            if (inGrid) this.moveTo(cell);
            popTitle.focus();
            this.load(link.href, iso);
        },

        async load(href, iso) {
            const { pop, popBody } = this.$refs;
            const controller = new AbortController();
            this.loading = controller;
            let shown;
            try {
                const url = new URL(href, window.location.href);
                url.hash = '';
                const response = await fetch(url, {
                    credentials: 'same-origin',
                    headers: { 'HX-Request': 'true', 'HX-Target': POPOVER_ID },
                    signal: controller.signal,
                });
                if (!response.ok) throw new Error(`HTTP ${response.status}`);
                shown = dayList(await response.text(), iso) || note(pop.getAttribute('data-empty'));
            } catch {
                if (controller.signal.aborted) return;
                shown = note(pop.getAttribute('data-error'));
            }
            if (this.loading !== controller) return;
            this.loading = null;
            popBody.replaceChildren(shown);
            popBody.removeAttribute('aria-busy');
        },

        expanded(cell, open) {
            const more = cell.querySelector('[data-sp-cal-more]');
            if (more) more.setAttribute('aria-expanded', open ? 'true' : 'false');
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
            const opener = this.opener;
            this.opener = null;
            if (refocus && opener && opener.isConnected) opener.focus();
        },
    };
}
