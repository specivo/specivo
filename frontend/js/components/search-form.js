function hiddenInput(name, value) {
    const input = document.createElement('input');
    input.type = 'hidden';
    input.name = name;
    input.value = value;
    return input;
}

export function searchForm() {
    return {
        init() {
            // On a narrow screen the row of tabs scrolls: show the chosen one.
            const row = this.$el.querySelector('.scope-tabs');
            const tab = row.querySelector('.scope-tab.active');
            if (tab) row.scrollLeft = tab.offsetLeft - row.offsetLeft - (row.clientWidth - tab.offsetWidth) / 2;
        },

        selectMode(event) {
            this.$refs.modeInput.value = event.currentTarget.dataset.value;
            this.$el.requestSubmit();
        },

        selectScope(event) {
            this.$refs.scopeInput.value = event.currentTarget.dataset.value;
            this.$el.requestSubmit();
        },

        addProject(event) {
            const key = event.detail.value;
            if (new FormData(this.$el).getAll('project_keys').includes(key)) return;
            this.$el.append(hiddenInput('project_keys', key));
            this.$el.requestSubmit();
        },

        setTags(event) {
            const scope = this.$refs.scopeInput;
            if (event.detail.length && !['issues', 'wiki'].includes(scope.value)) scope.value = 'all';
            this.$refs.tagInputs.replaceChildren(...event.detail.map(tag => hiddenInput('tag', tag)));
            this.$el.requestSubmit();
        },
    };
}
