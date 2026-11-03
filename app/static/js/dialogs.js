/* ═══ Dialogs: one keyboard contract for every .modal (F25) ═══
   Each dialog is opened and closed by its own code toggling `hidden`. This
   watches those toggles, so every dialog behaves alike without its code knowing:
     - opening moves focus inside (an element the opener focused, else
       [data-dialog-initial], else the first control) and makes the page behind
       inert;
     - Tab and Shift+Tab stay inside the topmost dialog;
     - Escape activates its [data-dialog-cancel] control, as a click would;
     - closing gives focus back to what had it before the dialog opened. */

const _DIALOG_FOCUSABLE = 'a[href], button, input, select, textarea, [tabindex]';
// Escape belongs to these first: they close themselves and leave the dialog open.
const _DIALOG_POPUPS = '.context-menu';
// Stay usable while a dialog is open: notifications carry their own buttons.
const _DIALOG_ALWAYS_LIVE = '#toast-container';

const _dialogStack = [];          // open dialogs, topmost last: { dialog, returnTo }
const _dialogInerted = new Set(); // page elements this module made inert
// The last two focused elements: an opener may focus inside its dialog before
// the dialog is noticed, so the one before that is where focus returns.
let _focusedNow = null;
let _focusedBefore = null;

function _dialogFocusables(dialog) {
    return [...dialog.querySelectorAll(_DIALOG_FOCUSABLE)].filter(element =>
        !element.disabled && element.tabIndex >= 0 && element.getClientRects().length > 0);
}

function _topDialog() {
    return _dialogStack.length ? _dialogStack[_dialogStack.length - 1].dialog : null;
}

/** Everything but the topmost dialog (and live notifications) is inert. */
function _applyDialogInertness() {
    _dialogInerted.forEach(element => { element.inert = false; });
    _dialogInerted.clear();
    const top = _topDialog();
    if (!top) return;
    for (const element of document.body.children) {
        const exempt = element === top || element.matches(_DIALOG_ALWAYS_LIVE) || element.inert;
        if (exempt) continue;
        element.inert = true;
        _dialogInerted.add(element);
    }
}

function _focusIntoDialog(dialog) {
    if (dialog.contains(document.activeElement)) return;
    const preferred = dialog.querySelector('[data-dialog-initial]');
    const body = dialog.querySelector('.modal-body');
    const target = (preferred && _dialogFocusables(dialog).includes(preferred) && preferred)
        || (body && _dialogFocusables(body)[0])
        || _dialogFocusables(dialog)[0];
    if (target) target.focus();
}

function _dialogOpened(dialog) {
    const returnTo = [_focusedNow, _focusedBefore].find(element => element && !dialog.contains(element)) || null;
    _dialogStack.push({ dialog, returnTo });
    _applyDialogInertness();
    _focusIntoDialog(dialog);
}

function _dialogClosed(dialog) {
    const at = _dialogStack.findIndex(entry => entry.dialog === dialog);
    if (at === -1) return;
    const [{ returnTo }] = _dialogStack.splice(at, 1);
    _applyDialogInertness();
    const top = _topDialog();
    const canReturn = returnTo && returnTo.isConnected && !returnTo.closest('[inert]')
        && (!top || top.contains(returnTo));
    if (canReturn) returnTo.focus();
    else if (top) _focusIntoDialog(top);
}

function _keepTabInside(event, dialog) {
    const focusables = _dialogFocusables(dialog);
    if (!focusables.length) { event.preventDefault(); return; }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const outside = !dialog.contains(document.activeElement);
    if (event.shiftKey && (outside || document.activeElement === first)) {
        event.preventDefault();
        last.focus();
    } else if (!event.shiftKey && (outside || document.activeElement === last)) {
        event.preventDefault();
        first.focus();
    }
}

function _onDialogKeydown(event) {
    const dialog = _topDialog();
    if (!dialog || event.defaultPrevented) return;
    if (event.key === 'Tab') { _keepTabInside(event, dialog); return; }
    if (event.key !== 'Escape' || document.querySelector(_DIALOG_POPUPS)) return;
    const cancel = dialog.querySelector('[data-dialog-cancel]');
    if (!cancel) return;
    event.preventDefault();
    cancel.click();
}

(function initDialogs() {
    const dialogs = [...document.querySelectorAll('.modal')];
    const observer = new MutationObserver(records => {
        for (const { target } of records) {
            const open = !target.classList.contains('hidden');
            const known = _dialogStack.some(entry => entry.dialog === target);
            if (open && !known) _dialogOpened(target);
            if (!open && known) _dialogClosed(target);
        }
    });
    dialogs.forEach(dialog => observer.observe(dialog, { attributes: true, attributeFilter: ['class'] }));
    document.addEventListener('focusin', event => {
        if (event.target === _focusedNow) return;
        _focusedBefore = _focusedNow;
        _focusedNow = event.target;
    });
    // Capture, registered before any popup's own listener, so a popup's Escape
    // is seen while the popup is still open.
    document.addEventListener('keydown', _onDialogKeydown, true);
})();
