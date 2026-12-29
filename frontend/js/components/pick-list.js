/* pickList: a field that takes several values, each found with a search field (filterCombobox in
   pickEvent mode) and shown as a row with a hidden input, so the form posts the rows as they are.
   With data-single the field takes one value and a pick replaces it.

   A row can carry a checkbox and be one of a radio group (the macro pick_list draws them); which
   one is chosen is `chosen`, the id of a row. Data attributes on the root:

     data-items          the rows the server rendered: [{id, name, note, checked, chosen}]
     data-single         one value only
     data-label-added    what the live region says after a pick ("%s added"), and so on:
     data-label-removed, data-label-known */

export function pickList() {
    return {
        items: [],
        chosen: '',
        announcement: '',

        init() {
            this.items = JSON.parse(this.$root.dataset.items || '[]');
            const chosen = this.items.find((item) => item.chosen);
            this.chosen = chosen ? chosen.id : '';
        },

        isEmpty() {
            return this.items.length === 0;
        },

        removeLabel(item) {
            return (this.$root.dataset.labelRemove || '%s').replace('%s', () => item.name);
        },

        _say(label, name) {
            const text = (this.$root.dataset[label] || '%s').replace('%s', () => name);
            this.announcement = '';
            this.$nextTick(() => { this.announcement = text; });
        },

        add(detail) {
            if (!detail || !detail.value) return;
            const row = { id: String(detail.value), name: detail.label || '', note: detail.secondary || '', checked: false };
            if (this.items.some((item) => item.id === row.id)) {
                this._say('labelKnown', row.name);
                return;
            }
            this.items = this.$root.dataset.single === undefined ? this.items.concat([row]) : [row];
            if (!this.chosen) this.chosen = row.id;
            this._say('labelAdded', row.name);
        },

        remove(item) {
            // Looked up now: $root is found from the button, which leaves the page with its row.
            const combo = this.$root.querySelector('[data-pick-combo]');
            this.items = this.items.filter((other) => other.id !== item.id);
            if (this.chosen === item.id) this.chosen = '';
            this._say('labelRemoved', item.name);
            // The button is gone with its row: the search field is what comes next, with its list closed.
            this.$nextTick(() => {
                if (combo) combo.dispatchEvent(new CustomEvent('sp-combo-quiet-focus'));
            });
        }
    };
}
