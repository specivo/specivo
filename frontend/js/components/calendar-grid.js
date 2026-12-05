/* calendarGrid: the month grid's keyboard model and its day popover (pages/calendar/_month.html).

   The grid is one tab stop: the selected day's cell (tabindex 0, set by the server). On init the
   links inside the cells leave the tab order, so Tab moves past the grid; the items stay
   reachable through the day's list. Keys on a cell:
   - arrow keys move a day or a week (rows are weeks), Home and End to the row's first and last
     day, Page Up and Page Down by four weeks (the edge of the grid stops them);
   - Enter or Space opens the day's list: in a popover at desktop widths, as the selected day under
     the grid (a boosted link, the page's own navigation) at 768px and below or when the day is empty.
   "+N more" opens the same popover. The popover is a non-modal dialog: Escape, its Close button,
   a click outside it or the focus leaving it close it, and the focus goes back to the day's cell
   (except after a click elsewhere). Its content is a copy of the day's <template>.
   Without JavaScript the cells' links are plain links and nothing here runs. */

const NARROW = '(max-width: 768px)';
const MOVES = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7, PageUp: -28, PageDown: 28 };

function isoShift(iso, days) {
    const [year, month, day] = iso.split('-').map(Number);
    const moved = new Date(Date.UTC(year, month - 1, day + days));
    return moved.toISOString().slice(0, 10);
}

export function calendarGrid() {
    return {
        opener: null,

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
            this.open(more.closest('[role="gridcell"]'));
        },

        onFocusOut(event) {
            const pop = this.$refs.pop;
            const next = event.relatedTarget;
            // No next element: the focus went to the page itself (a click on plain text), also outside.
            if (this.isOpen() && pop.contains(event.target) && !(next && pop.contains(next))) this.close(false);
        },

        openDay(cell) {
            const empty = !this.$el.querySelector(`template[data-sp-cal-daylist="${cell.getAttribute('data-date')}"]`);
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

        open(cell) {
            if (!cell) return;
            const iso = cell.getAttribute('data-date');
            const source = this.$el.querySelector(`template[data-sp-cal-daylist="${iso}"]`);
            if (!source) return;
            const { pop, popTitle, popBody } = this.$refs;
            popTitle.textContent = source.getAttribute('data-title') || '';
            popBody.replaceChildren(source.content.cloneNode(true));
            pop.hidden = false;
            this.expanded(cell, true);
            this.place(pop, cell);
            this.opener = cell;
            this.moveTo(cell);
            popTitle.focus();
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
            pop.hidden = true;
            popBody.replaceChildren();
            if (this.opener) this.expanded(this.opener, false);
            const opener = this.opener;
            this.opener = null;
            if (refocus && opener && opener.isConnected) opener.focus();
        },
    };
}
