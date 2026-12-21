let menuSequence = 0;

function linkAtCursor(editor) {
    if (editor.somethingSelected()) return null;
    const end = editor.getCursor();
    const before = editor.getLine(end.line).slice(Math.max(0, end.ch - 258), end.ch);
    const match = /\[\[([^\]|[]{0,256})$/.exec(before);
    if (!match) return null;
    return { start: { line: end.line, ch: end.ch - match[0].length }, end, query: match[1] };
}

function positionMenu(editor, menu) {
    const caret = editor.cursorCoords(null, 'window');
    const left = Math.max(8, Math.min(caret.left, window.innerWidth - menu.offsetWidth - 8));
    const below = window.innerHeight - caret.bottom - 8;
    const above = caret.top - 8;
    menu.style.left = left + 'px';
    menu.style.right = 'auto';
    menu.style.maxHeight = Math.max(below, above, 0) + 'px';
    menu.style.top = (menu.offsetHeight <= below || below >= above
        ? caret.bottom : Math.max(8, caret.top - menu.offsetHeight)) + 'px';
}

export function attachWikiLinkAutocomplete(editor, wrapper, endpoint, label) {
    const menu = document.createElement('ul');
    menu.className = 'sp-ac-menu sp-wiki-link-menu';
    menu.id = 'sp-wiki-link-menu-' + ++menuSequence;
    menu.setAttribute('role', 'listbox');
    menu.setAttribute('aria-label', label);
    menu.hidden = true;
    wrapper.append(menu);

    const input = editor.getInputField();
    input.setAttribute('aria-autocomplete', 'list');
    input.setAttribute('aria-controls', menu.id);
    let timer;
    let pending;
    let match;
    let rows = [];
    let active = 0;

    function close() {
        clearTimeout(timer);
        pending?.abort();
        match = null;
        rows = [];
        menu.hidden = true;
        menu.replaceChildren();
        input.removeAttribute('aria-activedescendant');
    }

    function choose(index) {
        const { start, end } = match;
        const target = rows[index].target;
        const right = editor.getLine(end.line).slice(end.ch);
        const to = right.startsWith(']]') ? { line: end.line, ch: end.ch + 2 } : end;
        close();
        editor.replaceRange('[[' + target + ']]', start, to, '+input');
        editor.focus();
    }

    function select(index) {
        active = (index + rows.length) % rows.length;
        Array.from(menu.children).forEach((option, i) => {
            option.setAttribute('aria-selected', String(i === active));
            option.classList.toggle('sp-ac-row-active', i === active);
        });
        input.setAttribute('aria-activedescendant', menu.children[active].id);
        menu.children[active].scrollIntoView({ block: 'nearest' });
    }

    async function fetchOptions(request, query) {
        try {
            const result = await spFetch(endpoint + '?' + new URLSearchParams({ q: query }), { signal: request.signal });
            const suggestions = result.ok ? await result.json() : [];
            if (request.signal.aborted || !suggestions.length) return;
            rows = suggestions;
            menu.replaceChildren(...rows.map((row, i) => {
                const option = document.createElement('li');
                option.className = 'sp-ac-row';
                option.id = menu.id + '-' + i;
                option.setAttribute('role', 'option');
                option.textContent = row.target;
                option.addEventListener('mousedown', event => event.preventDefault());
                option.addEventListener('click', () => choose(i));
                return option;
            }));
            menu.hidden = false;
            positionMenu(editor, menu);
            select(0);
        } catch (_error) {
            if (!request.signal.aborted) close();
        }
    }

    function update() {
        const next = linkAtCursor(editor);
        if (next && match?.query === next.query && match.end.ch === next.end.ch && match.end.line === next.end.line) return;
        close();
        if (!next) return;
        match = next;
        const request = new AbortController();
        pending = request;
        timer = setTimeout(() => fetchOptions(request, next.query), 200);
    }

    function keydown(_editor, event) {
        if (event.key === 'Escape' && match) {
            close();
        } else if (menu.hidden || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) {
            return;
        } else if (event.key === 'Enter') {
            choose(active);
        } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            select(active + (event.key === 'ArrowDown' ? 1 : -1));
        } else {
            return;
        }
        event.preventDefault();
    }

    editor.on('cursorActivity', update);
    editor.on('keydown', keydown);
    editor.on('blur', close);
    editor.on('scroll', close);
    return () => {
        close();
        editor.off('cursorActivity', update);
        editor.off('keydown', keydown);
        editor.off('blur', close);
        editor.off('scroll', close);
        input.removeAttribute('aria-autocomplete');
        input.removeAttribute('aria-controls');
        menu.remove();
    };
}
