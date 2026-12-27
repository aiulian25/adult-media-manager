/* ═══ Keyboard review and the command palette (R14) ═══
   One registry of commands, each with the context it applies to. A key runs its
   command only when no dialog is open and, for keys without Ctrl or Alt, only
   when focus is not in a text field — so typing never runs anything. The
   palette (toolbar "Commands", or ?) lists what applies to the focused card in
   the current language, runs any of it, and lets each key be changed; changed
   keys are kept in this browser. Review decisions only change the selection and
   the saved review: Rename is reachable from the palette only, and still shows
   its preview to confirm. */

const COMMAND_KEYS_STORAGE = 'amm_command_keys';
const COMMAND_MODIFIER_KEYS = new Set(['Shift', 'Control', 'Alt', 'Meta', 'CapsLock', 'AltGraph']);
// Keys that belong to typing, dialogs and focus; a command may not take them.
const COMMAND_RESERVED_KEYS = new Set(['Tab', 'Escape', 'Enter', ' ', 'Backspace', 'Delete',
    'Ctrl+a', 'Ctrl+c', 'Ctrl+v', 'Ctrl+x', 'Ctrl+z', 'Ctrl+y', 'Ctrl+r', 'Ctrl+w', 'Ctrl+t', 'Ctrl+l']);
// Where a plain key is text: a checkbox or a button is not, so a card's checkbox keeps the shortcuts.
const COMMAND_EDITABLE = 'input:not([type=checkbox]):not([type=radio]):not([type=button]):not([type=submit]), '
    + 'textarea, select, [contenteditable=""], [contenteditable="true"]';
const COMMAND_FILTER_CYCLE = ['all', 'review', 'high', 'confirmed', 'unmatched'];
const COMMAND_CARD_PREFIX = 'match-item-';

let _reviewCursor = null;          // matchedResults index of the current card
let _commandContextAtOpen = null;  // what the palette's commands act on
let _commandCapturing = null;      // command id waiting for its new key
let _commandActive = 0;            // highlighted palette option

const _clickIn = selector => () => document.getElementById(selector)?.click();
const _hasCards = context => context.cards.length > 0;

const COMMANDS = [
    { id: 'palette', key: '?', when: () => true, run: openCommandPalette },
    { id: 'next', key: 'j', when: _hasCards, run: context => _moveReviewCursor(context, 1) },
    { id: 'previous', key: 'k', when: _hasCards, run: context => _moveReviewCursor(context, -1) },
    { id: 'accept', key: 'a', when: context => context.matched, run: context => _decide(context, 'accept') },
    { id: 'reject', key: 'x', when: context => context.matched, run: context => _decide(context, 'reject') },
    { id: 'postpone', key: 'p', when: context => context.matched, run: context => _decide(context, 'postpone') },
    { id: 'compare', key: 'c', when: context => context.alternatives, run: context => _clickInCard(context, '[data-alts-toggle]') },
    { id: 'edit', key: 'e', when: context => context.card !== null, run: context => _clickInCard(context, '[data-edit]') },
    { id: 'filter', key: 'f', when: context => matchedResults.some(result => result.match), run: _cycleMatchFilter },
    { id: 'rename', execution: true, when: () => !btnRename.disabled, run: () => btnRename.click() },
    { id: 'update_metadata', when: _hasCards, run: () => openPatchModal() },
    { id: 'library', when: () => true, run: _clickIn('btn-library') },
    { id: 'history', when: () => true, run: _clickIn('btn-history') },
    { id: 'settings', when: () => true, run: _clickIn('btn-settings') },
];

// ── Keys ────────────────────────────────────────────────────────────────────

function _keyName(event) {
    const key = event.key.length === 1 ? event.key.toLowerCase() : event.key;
    return `${event.ctrlKey || event.metaKey ? 'Ctrl+' : ''}${event.altKey ? 'Alt+' : ''}${key}`;
}

function _keyLabel(name) {
    return name === ' ' ? 'Space' : name.replace(/(^|\+)([a-z])$/, (_, plus, letter) => plus + letter.toUpperCase());
}

function _savedKeys() {
    try {
        const saved = JSON.parse(localStorage.getItem(COMMAND_KEYS_STORAGE));
        return saved && typeof saved === 'object' ? saved : {};
    } catch (_) {
        return {};
    }
}

/** Each command's key: the one this browser chose, else its default. Execution commands have none. */
function _commandKeys() {
    const saved = _savedKeys();
    return Object.fromEntries(COMMANDS.map(command => {
        const chosen = typeof saved[command.id] === 'string' ? saved[command.id] : command.key;
        return [command.id, command.execution ? null : chosen || null];
    }));
}

function _saveKeys(keys) {
    try {
        localStorage.setItem(COMMAND_KEYS_STORAGE, JSON.stringify(keys));
    } catch (_) { /* storage unavailable: the change lasts until reload */ }
}

// ── Context: what the commands act on ───────────────────────────────────────

function _reviewCards() {
    return [...resultsContainer.querySelectorAll(`[id^="${COMMAND_CARD_PREFIX}"]`)];
}

function _cardIndex(card) {
    return Number(card.id.slice(COMMAND_CARD_PREFIX.length));
}

/** The focused card wins; otherwise the card the review last moved to. */
function _commandContext() {
    const cards = _reviewCards();
    const focused = document.activeElement?.closest?.(`[id^="${COMMAND_CARD_PREFIX}"]`);
    const card = cards.includes(focused) ? focused
        : cards.find(candidate => _cardIndex(candidate) === _reviewCursor) || null;
    const index = card ? _cardIndex(card) : null;
    const result = card ? matchedResults[index] : null;
    return {
        cards, card, index, result,
        matched: Boolean(result && result.match),
        alternatives: Boolean(card && card.querySelector('[data-alts-toggle]:not([hidden])')),
    };
}

function _announce(text) {
    const status = document.getElementById('command-status');
    if (status) status.textContent = text;
}

function _cardName(result) {
    return (result.match && result.match.title) || (result.original && result.original.filename) || '';
}

// ── Review commands ─────────────────────────────────────────────────────────

function _showCard(row) {
    // A row of the expanded list may not have its card yet: it is built on arrival.
    const card = _buildWaitingCard(row);
    resultsContainer.querySelectorAll(`.${CURRENT_CARD_CLASS}`).forEach(other => {
        other.classList.remove(CURRENT_CARD_CLASS);
        other.removeAttribute('aria-current');
    });
    _reviewCursor = _cardIndex(card);
    _markCurrentCard(card);
    card.focus({ preventScroll: true });
    card.scrollIntoView({ block: 'nearest' });
}

function _moveReviewCursor(context, step) {
    const { cards, card } = context;
    const at = cards.indexOf(card);
    const start = step > 0 ? 0 : cards.length - 1;
    const next = at === -1 ? start : Math.min(cards.length - 1, Math.max(0, at + step));
    _showCard(cards[next]);
}

/** Redraw the card of the row that `changed` and stay on `index`, or on the card
 *  now in its place. Only that card is rebuilt, unless the change took it out of
 *  the filtered list; then the list is. */
function _redrawAt(index, position, changed) {
    _redrawCard(changed);
    const cards = _reviewCards();
    const card = document.getElementById(COMMAND_CARD_PREFIX + index) || cards[Math.min(position, cards.length - 1)];
    if (card) _showCard(card);
}

const DECISIONS = {
    accept(result, index) {
        delete result.postponed;
        result.approved = true;
        selectedMatchIndices.add(index);
        if (!result.user_confirmed) _confirmOnServer(result, result.match, result.match, () => _redrawAt(_reviewCursor, 0, index));
    },
    reject(result, index) {
        delete result.postponed;
        selectedMatchIndices.delete(index);
    },
    postpone(result, index) {
        result.postponed = true;
        selectedMatchIndices.delete(index);
    },
};

/** Accept, reject or postpone the current card, then go on to the next one. */
function _decide(context, decision) {
    const { cards, card, index, result } = context;
    const position = cards.indexOf(card);
    const following = cards[position + 1] || card;
    DECISIONS[decision](result, index);
    _announce(t(`commands.done_${decision}`, { name: _cardName(result) }));
    _redrawAt(_cardIndex(following), position + 1, index);
}

function _clickInCard(context, selector) {
    context.card.querySelector(selector)?.click();
}

function _cycleMatchFilter() {
    const next = COMMAND_FILTER_CYCLE[(COMMAND_FILTER_CYCLE.indexOf(matchFilter) + 1) % COMMAND_FILTER_CYCLE.length];
    setMatchFilter(next);
    _announce(t('commands.filter_now', { filter: t(`match.filter_${next}`) }));
    const first = _reviewCards()[0];
    if (first) _showCard(first);
}

// ── Running a key ───────────────────────────────────────────────────────────

function _onCommandKey(event) {
    if (event.defaultPrevented || event.isComposing || _commandCapturing || _topDialog()) return;
    const modified = event.ctrlKey || event.metaKey || event.altKey;
    const typing = event.target.closest?.(COMMAND_EDITABLE);
    if (typing && !modified) return;
    const keys = _commandKeys();
    const name = _keyName(event);
    const command = COMMANDS.find(candidate => keys[candidate.id] === name);
    if (!command) return;
    const context = _commandContext();
    if (!command.when(context)) return;
    event.preventDefault();
    command.run(context);
}

// ── The palette ─────────────────────────────────────────────────────────────

function _contextLine(context) {
    const startKey = _commandKeys().next;
    if (context.card) return t('commands.context_card', { name: _cardName(context.result) });
    if (context.cards.length) return t('commands.context_review', { key: startKey ? _keyLabel(startKey) : t('commands.key_none') });
    return t('commands.context_none');
}

function _paletteCommands() {
    const wanted = document.getElementById('command-filter').value.trim().toLowerCase();
    return COMMANDS.filter(command => command.when(_commandContextAtOpen))
        .filter(command => t(`commands.cmd_${command.id}`).toLowerCase().includes(wanted));
}

function _commandOption(command, keys, active) {
    const option = document.createElement('li');
    option.id = `command-option-${command.id}`;
    option.className = 'command-option';
    option.setAttribute('role', 'option');
    option.setAttribute('aria-selected', String(active));
    const label = document.createElement('span');
    label.className = 'command-label';
    label.textContent = t(`commands.cmd_${command.id}`);
    const key = document.createElement('kbd');
    key.textContent = keys[command.id] ? _keyLabel(keys[command.id]) : t('commands.key_none');
    option.append(label, key);
    option.addEventListener('click', event => {
        if (!event.target.closest('button')) _runFromPalette(command);
    });
    if (!command.execution) {
        const change = document.createElement('button');
        change.type = 'button';
        change.className = 'glass-btn command-change';
        change.textContent = t('commands.change');
        change.setAttribute('aria-label', t('commands.change_for', { command: label.textContent }));
        change.addEventListener('click', () => _startCapture(command));
        option.appendChild(change);
    }
    return option;
}

function _renderCommandList() {
    const commands = _paletteCommands();
    _commandActive = Math.min(_commandActive, Math.max(0, commands.length - 1));
    const keys = _commandKeys();
    const list = document.getElementById('command-list');
    const filter = document.getElementById('command-filter');
    if (!commands.length) {
        const empty = document.createElement('li');
        empty.className = 'set-hint';
        empty.textContent = t('commands.empty');
        list.replaceChildren(empty);
        filter.removeAttribute('aria-activedescendant');
        return;
    }
    list.replaceChildren(...commands.map((command, at) => _commandOption(command, keys, at === _commandActive)));
    filter.setAttribute('aria-activedescendant', `command-option-${commands[_commandActive].id}`);
}

function openCommandPalette() {
    _commandContextAtOpen = _commandContext();
    _commandActive = 0;
    const filter = document.getElementById('command-filter');
    filter.value = '';
    document.getElementById('command-context').textContent = _contextLine(_commandContextAtOpen);
    document.getElementById('command-capture').textContent = '';
    _renderCommandList();
    document.getElementById('command-modal').classList.remove('hidden');
    filter.focus();
}

function _closeCommandPalette() {
    _commandCapturing = null;
    document.getElementById('command-modal').classList.add('hidden');
}

function _runFromPalette(command) {
    const context = _commandContextAtOpen;
    _closeCommandPalette();
    // After the dialog has handed focus back, so the command decides where focus goes.
    setTimeout(() => command.run(context));
}

function _onPaletteKey(event) {
    const commands = _paletteCommands();
    const steps = { ArrowDown: 1, ArrowUp: -1 };
    if (event.key in steps && commands.length) {
        event.preventDefault();
        _commandActive = (_commandActive + steps[event.key] + commands.length) % commands.length;
        _renderCommandList();
        document.getElementById(`command-option-${commands[_commandActive].id}`).scrollIntoView({ block: 'nearest' });
        return;
    }
    if (event.key === 'Enter' && commands[_commandActive]) {
        event.preventDefault();
        _runFromPalette(commands[_commandActive]);
    }
}

// ── Changing a key ──────────────────────────────────────────────────────────

function _startCapture(command) {
    _commandCapturing = command.id;
    document.getElementById('command-capture').textContent =
        t('commands.capture', { command: t(`commands.cmd_${command.id}`) });
}

function _endCapture(message) {
    _commandCapturing = null;
    document.getElementById('command-capture').textContent = message;
    _renderCommandList();
    document.getElementById('command-filter').focus();
}

/** Window capture: runs before the dialog's own Escape handling. */
function _onCaptureKey(event) {
    if (!_commandCapturing || COMMAND_MODIFIER_KEYS.has(event.key)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (event.key === 'Escape') { _endCapture(t('commands.capture_cancelled')); return; }
    const name = _keyName(event);
    const label = _keyLabel(name);
    const commandName = t(`commands.cmd_${_commandCapturing}`);
    if (COMMAND_RESERVED_KEYS.has(name)) {
        document.getElementById('command-capture').textContent = t('commands.capture_reserved', { key: label });
        return;
    }
    const keys = _commandKeys();
    const holder = COMMANDS.find(command => command.id !== _commandCapturing && keys[command.id] === name);
    if (holder) {
        document.getElementById('command-capture').textContent =
            t('commands.capture_conflict', { key: label, command: t(`commands.cmd_${holder.id}`) });
        return;
    }
    _saveKeys({ ..._savedKeys(), [_commandCapturing]: name });
    _endCapture(t('commands.capture_saved', { command: commandName, key: label }));
}

function _resetCommandKeys() {
    try {
        localStorage.removeItem(COMMAND_KEYS_STORAGE);
    } catch (_) { /* nothing was stored */ }
    _endCapture(t('commands.reset_done'));
}

(function initCommands() {
    document.addEventListener('keydown', _onCommandKey);
    window.addEventListener('keydown', _onCaptureKey, true);
    document.getElementById('btn-commands')?.addEventListener('click', openCommandPalette);
    document.getElementById('command-close')?.addEventListener('click', _closeCommandPalette);
    document.getElementById('command-reset')?.addEventListener('click', _resetCommandKeys);
    const filter = document.getElementById('command-filter');
    filter?.addEventListener('input', () => { _commandActive = 0; _renderCommandList(); });
    filter?.addEventListener('keydown', _onPaletteKey);
})();
