/* Plural forms rendered by the server, picked in the browser. */

/**
 * The pattern for *count* from *forms* (CLDR plural category -> text with
 * "%(num)s", rendered by the server in the page's language), filled in.
 */
export function plural(count, forms, lang) {
    forms = forms || {};
    var category;
    try {
        category = new Intl.PluralRules(lang || undefined).select(count);
    } catch (_e) {
        category = count === 1 ? 'one' : 'other';
    }
    var pattern = forms[category] || forms.other || '';
    return String(pattern).replace('%(num)s', String(count));
}
