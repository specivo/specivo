/* meetingParticipants: the participants of the meeting form (pages/meetings/form.html).

   Each participant is a chip holding two hidden inputs: `participant` (`kind:role:value`:
   `u:attendee:12` a member, `x:attendee:7` a guest, `n:attendee:Name` a new guest by name) and
   `participant_label` (what the chip says when the form comes back with an error). The chips the
   server rendered stay plain DOM; the ones added here come from `added`. Two pickers add to it
   (filterCombobox in pickEvent mode: `sp-meeting-member-pick`, `sp-meeting-guest-pick`), and the
   "new guest" field adds a name. A person already on the list is not added twice. Each change is
   announced in the fieldset's live region. Without JavaScript the server's chips are posted as
   they are. */

function tokens(root) {
    return Array.from(root.querySelectorAll('input[name="participant"]')).map((input) => input.value);
}

export function meetingParticipants() {
    return {
        added: [],
        newName: '',
        announcement: '',

        _label(name) {
            return this.$root.getAttribute(`data-label-${name}`) || '';
        },

        _say(text) {
            this.announcement = '';
            this.$nextTick(() => { this.announcement = text; });
        },

        _add(token, label, guest) {
            const name = String(label || '').trim();
            if (!name) return;
            if (tokens(this.$root).includes(token)) {
                this._say(name);
                return;
            }
            this.added.push({ token, label: name, guest });
            this._say(name);
        },

        addMember(detail) {
            if (!detail || !detail.value) return;
            this._add(`u:attendee:${detail.value}`, detail.label, false);
        },

        addGuest(detail) {
            if (!detail || !detail.value) return;
            this._add(`x:attendee:${detail.value}`, detail.label, true);
        },

        addName() {
            const name = this.newName.trim();
            if (!name) return;
            // The same name typed twice, in any case, is one person.
            const lower = name.toLowerCase();
            const known = tokens(this.$root).some((t) => t.startsWith('n:') && t.split(':').slice(2).join(':').toLowerCase() === lower);
            if (!known) this._add(`n:attendee:${name}`, name, true);
            this.newName = '';
        },

        removeAdded(person) {
            this.added = this.added.filter((p) => p.token !== person.token);
            this._say(this.removeLabel(person));
        },

        removeServer(event) {
            const item = event.target.closest('li');
            if (!item) return;
            const name = item.querySelector('.sp-meeting-person-name');
            const list = item.parentElement;
            item.remove();
            this._say(`${this._label('remove')} ${name ? name.textContent.trim() : ''}`.trim());
            // The focus would be lost with the button: move it to the next chip's button, else the member field.
            const next = list && list.querySelector('.sp-meeting-person-remove');
            const field = this.$root.querySelector('input[role="combobox"]');
            (next || field)?.focus();
        },

        removeLabel(person) {
            return `${this._label('remove')} ${person.label}`.trim();
        },
    };
}
