/* A form that was answered with its own page: the focus goes to what came of it, the reason it was
   refused or a preview, marked data-sp-form-outcome with tabindex="-1". */

export function initFormOutcome() {
    const outcome = document.querySelector('[data-sp-form-outcome]');
    if (outcome) outcome.focus();
}
