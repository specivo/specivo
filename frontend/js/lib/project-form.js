/* The modules a new project starts with: issue tracking, meetings and
   conversations, plus the wiki and time tracking when they are ticked. Meetings
   and conversations can be switched off later in the project's settings. */
export function projectModules(wiki, time) {
    var modules = ['issue_tracking', 'meetings', 'conversations'];
    if (wiki) modules.push('wiki');
    if (time) modules.push('time_tracking');
    return modules;
}

/* The body of a create-project request from a form holding name, identifier,
   key, description, parentKey, color, moduleWiki and moduleTime. */
export function projectCreateBody(form) {
    return {
        name: form.name,
        identifier: form.identifier,
        key: form.key,
        description: form.description || null,
        parent_key: form.parentKey || null,
        color: form.color || null,
        modules: projectModules(form.moduleWiki, form.moduleTime)
    };
}

/* Scroll the dialog that holds `el` (or sits inside it) back to the top, where the form's error message
   sits, so an error after Save is in view even when the body was scrolled down. */
export function showModalError(el) {
    if (!el) return;
    var modal = el.closest('.sp-modal') || el.querySelector('.sp-modal');
    var body = modal && modal.querySelector('.sp-modal-body');
    if (body) body.scrollTop = 0;
}
