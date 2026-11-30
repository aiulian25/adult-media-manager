// ═══ Browse Modal ═══

// Keyboard file-selection state (files mode). browseFocusIdx is the row the
// arrow keys move and Space toggles; browseAnchorIdx is the fixed end of a
// Shift range. Both index into window._browsePaths and reset on every reload.
let browseFocusIdx  = -1;
let browseAnchorIdx = -1;

async function openBrowseModal() {
    browseModal.classList.remove('hidden');
    // Derive a directory to start from. If scanPath contains files or a
    // comma-separated list, walk up to the parent directory so the browse
    // API never receives a file path.
    let startPath = firstScanPath(scanPath.value) || _getDefaultBrowsePath();
    const lastSlash = startPath.lastIndexOf('/');
    const lastName  = startPath.substring(lastSlash + 1);
    if (lastName.includes('.')) {
        // Looks like a filename — use its parent directory
        startPath = startPath.substring(0, lastSlash) || _getDefaultBrowsePath();
    }
    currentBrowsePath = startPath || _getDefaultBrowsePath();
    browseHistory = [];
    selectedFiles = [];
    // Reflect the persisted "Show hidden" choice in the checkbox before loading.
    const hiddenCb = document.getElementById('browse-show-hidden');
    if (hiddenCb) hiddenCb.checked = _browseShowHidden();
    updateBrowseSelectionMode(browseSelectionMode);
    loadBrowseDirectory(currentBrowsePath);
}

// Whether the picker should include dot-files/dirs. Persisted so the choice
// survives reopening the modal and restarting the app.
function _browseShowHidden() {
    return localStorage.getItem('amm_browse_show_hidden') === '1';
}

/** Small DOM helper — listings carry filesystem names and are built as nodes. */
function _bEl(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
}

/** One directory row: empty control column · name with a trailing "/" · enter chevron. */
function _bDirRow(item, i) {
    const row = _bEl('div', 'b-row dir');
    row.dataset.didx = String(i);
    row.setAttribute('role', 'button');
    row.tabIndex = -1;
    row.appendChild(_bEl('span', 'b-cb'));
    const name = _bEl('span', 'b-name');
    // ".." already reads as a path; every other directory gets the shell's
    // trailing slash instead of a folder emoji.
    name.append(document.createTextNode(item.name === '..' ? '../' : item.name));
    if (item.name !== '..') name.appendChild(_bEl('i', null, '/'));
    row.appendChild(name);
    const chevron = _bEl('span', 'b-enter', '›');
    chevron.setAttribute('aria-hidden', 'true');
    row.appendChild(chevron);
    return row;
}

/** One file row: checkbox in the shared 16px column · name · size. */
function _bFileRow(item, i, isSelected) {
    const row = _bEl('div', `b-row file${isSelected ? ' is-sel' : ''}`);
    row.dataset.fidx = String(i);
    row.setAttribute('role', 'checkbox');
    row.setAttribute('aria-checked', String(isSelected));
    row.tabIndex = -1;
    const wrap = _bEl('span', 'b-cb');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = isSelected;
    cb.tabIndex = -1;
    // Visual indicator only: the delegated row handler owns selection so that
    // Shift-range and Ctrl-toggle work from anywhere on the row.
    cb.style.pointerEvents = 'none';
    cb.setAttribute('aria-hidden', 'true');
    wrap.appendChild(cb);
    row.appendChild(wrap);
    row.appendChild(_bEl('span', 'b-name', item.name));
    const size = formatFileSize(item.size);
    if (size) row.appendChild(_bEl('span', 'b-size', size));
    return row;
}

async function loadBrowseDirectory(path) {
    const list = document.getElementById('browse-list');
    // Opening a folder from the keyboard keeps the keyboard in the listing.
    const keyboardInList = list.contains(document.activeElement);
    document.getElementById('browse-path').textContent = path;
    list.replaceChildren(_bEl('div', 'b-empty', t('browse.loading')));

    try {
        const response = await fetch(`/api/browse?path=${encodeURIComponent(path)}&show_hidden=${_browseShowHidden()}`);
        if (!response.ok) throw new Error('Failed to browse');

        const data = await response.json();
        currentBrowsePath = data.path;

        document.getElementById('browse-path').textContent = data.path;

        const directories = data.items.filter(item => item.type === 'directory');
        const files = data.items.filter(item => item.type === 'file');

        // Index-keyed globals: rows carry only an index, so names containing
        // ( ) ! ' or quotes never reach a parser of any kind.
        window._browseDirs  = directories.map(d => d.path);
        window._browsePaths = files.map(f => f.path);
        window._browseSizes = files.map(f => f.size);

        const frag = document.createDocumentFragment();
        directories.forEach((item, i) => frag.appendChild(_bDirRow(item, i)));

        // Files only in file-selection mode; directories stay listed either way
        // so navigation keeps working.
        if (browseSelectionMode === 'files') {
            files.forEach((item, i) => frag.appendChild(
                _bFileRow(item, i, selectedFiles.some(f => f.path === item.path))));
        }

        // A fresh listing invalidates the old focus/anchor indices.
        browseFocusIdx  = -1;
        browseAnchorIdx = -1;

        if (frag.childNodes.length) list.replaceChildren(frag);
        else list.replaceChildren(_bEl('div', 'b-empty', t('browse.empty')));
        const firstRow = list.querySelector('.b-row');
        if (firstRow) firstRow.tabIndex = 0;
        if (firstRow && keyboardInList) firstRow.focus();
        updateSelectionCounter();
        updateBrowseBackBtn();

    } catch (error) {
        list.replaceChildren(_bEl('div', 'b-empty is-error',
            `${t('browse.error')} ${error.message}`));
    }
}

function navigateDir(path) {
    browseHistory.push(currentBrowsePath);
    loadBrowseDirectory(path);
}

function browseBack() {
    if (browseHistory.length === 0) return;
    const prev = browseHistory.pop();
    loadBrowseDirectory(prev);
}

function updateBrowseBackBtn() {
    const btn = document.getElementById('browse-back');
    if (btn) btn.disabled = browseHistory.length === 0;
}

function updateBrowseSelectionMode(mode) {
    browseSelectionMode = mode;
    document.getElementById('browse-mode-folder').classList.toggle('is-on', mode === 'folder');
    document.getElementById('browse-mode-files').classList.toggle('is-on', mode === 'files');

    if (mode === 'folder') selectedFiles = [];

    // Keyboard-selection hint is only relevant when picking files.
    const hint = document.getElementById('browse-kbd-hint');
    if (hint) hint.hidden = (mode !== 'files');

    // Reload current directory to show/hide files
    if (currentBrowsePath) {
        loadBrowseDirectory(currentBrowsePath);
    } else {
        updateSelectionCounter();   // keeps the footer honest before the first load
    }
}

// ── Index-based file selection (supports checkbox click, Shift-range and
//    keyboard navigation, all sharing one source of truth) ──────────────────

/** True if the file at index `idx` (into _browsePaths) is currently selected. */
function _isFileIdxSelected(idx) {
    const p = (window._browsePaths || [])[idx];
    return p != null && selectedFiles.some(f => f.path === p);
}

/** Select/deselect the file at `idx` and sync its row's checkbox + highlight. */
function _setFileIdxSelected(idx, selected) {
    const p = (window._browsePaths || [])[idx];
    if (p == null) return;
    const at = selectedFiles.findIndex(f => f.path === p);
    if (selected && at === -1)      selectedFiles.push({ path: p, size: (window._browseSizes || [])[idx] });
    else if (!selected && at !== -1) selectedFiles.splice(at, 1);

    const row = document.querySelector(`.b-row.file[data-fidx="${idx}"]`);
    if (row) {
        row.classList.toggle('is-sel', selected);
        row.setAttribute('aria-checked', String(selected));
        const cb = row.querySelector('input[type="checkbox"]');
        if (cb) cb.checked = selected;
    }
}

function _toggleFileIdx(idx) { _setFileIdxSelected(idx, !_isFileIdxSelected(idx)); }

/** Select every file between two indices inclusive (Shift-range). */
function _selectFileRange(a, b) {
    const lo = Math.min(a, b), hi = Math.max(a, b);
    for (let i = lo; i <= hi; i++) _setFileIdxSelected(i, true);
    updateSelectionCounter();
}

/** Select all files in the current listing (Ctrl/Cmd+A). */
function _selectAllFiles() {
    const n = (window._browsePaths || []).length;
    for (let i = 0; i < n; i++) _setFileIdxSelected(i, true);
    updateSelectionCounter();
}

/** Move the keyboard focus ring to file `idx`, scrolling it into view. */
function _setBrowseFocus(idx) {
    const n = (window._browsePaths || []).length;
    if (n === 0) { browseFocusIdx = -1; return; }
    idx = Math.max(0, Math.min(n - 1, idx));
    document.querySelectorAll('.b-row.file.is-foc')
        .forEach(el => el.classList.remove('is-foc'));
    const row = document.querySelector(`.b-row.file[data-fidx="${idx}"]`);
    if (row) {
        row.classList.add('is-foc');
        _takeBrowseRowFocus(row);
    }
    browseFocusIdx = idx;
}

/** The listing has one tab stop, the row last moved to; arrows move it. */
function _takeBrowseRowFocus(row) {
    document.querySelectorAll('#browse-list .b-row').forEach(other => { other.tabIndex = -1; });
    row.tabIndex = 0;
    row.focus();
    row.scrollIntoView({ block: 'nearest' });
}

function _openBrowseDirRow(row) {
    const path = (window._browseDirs || [])[parseInt(row.dataset.didx, 10)];
    if (path != null) navigateDir(path);
}

/** Arrow-key move to `row`; with Shift between files, extend the range. */
function _moveBrowseFocus(fromRow, row, extend) {
    if (!row.classList.contains('file')) {
        document.querySelectorAll('.b-row.file.is-foc').forEach(el => el.classList.remove('is-foc'));
        browseFocusIdx = -1;
        _takeBrowseRowFocus(row);
        return;
    }
    const idx = parseInt(row.dataset.fidx, 10);
    if (extend && fromRow.classList.contains('file')) {
        if (browseAnchorIdx < 0) browseAnchorIdx = parseInt(fromRow.dataset.fidx, 10);
        _selectFileRange(browseAnchorIdx, idx);
    }
    _setBrowseFocus(idx);
}

/** Delegated click on a file row — handles plain, Ctrl (toggle) and Shift (range). */
function onBrowseFileClick(e, idx) {
    if (e.shiftKey && browseAnchorIdx >= 0) {
        _selectFileRange(browseAnchorIdx, idx);
    } else {
        _toggleFileIdx(idx);
        browseAnchorIdx = idx;
        updateSelectionCounter();
    }
    _setBrowseFocus(idx);
}

// Back-compat shim: select/deselect a single file by its path.
function toggleFileSelection(filePath) {
    const idx = (window._browsePaths || []).indexOf(filePath);
    if (idx === -1) return;
    _toggleFileIdx(idx);
    browseAnchorIdx = idx;
    _setBrowseFocus(idx);
    updateSelectionCounter();
}

// Keyboard in the listing: ↑/↓ move between folders and files, Home/End jump,
// Enter or Space opens a folder, Space toggles a file, Shift+↑/↓ extends a file
// range, Ctrl/Cmd+A selects all files, Enter confirms the selection. Only while
// focus is on a row, so Space and Enter on every other control keep their meaning.
function onBrowseKeydown(e) {
    if (browseModal.classList.contains('hidden')) return;
    const list = document.getElementById('browse-list');
    const row = document.activeElement && document.activeElement.closest('.b-row');
    if (!row || !list.contains(row)) return;
    const rows = [...list.querySelectorAll('.b-row')];
    const at = rows.indexOf(row);
    const isFile = row.classList.contains('file');
    const fileIdx = isFile ? parseInt(row.dataset.fidx, 10) : -1;
    const isSpace = e.key === ' ' || e.key === 'Spacebar';

    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        const step = e.key === 'ArrowDown' ? 1 : -1;
        _moveBrowseFocus(row, rows[Math.max(0, Math.min(rows.length - 1, at + step))], e.shiftKey);
    } else if (e.key === 'Home' || e.key === 'End') {
        e.preventDefault();
        _moveBrowseFocus(row, e.key === 'Home' ? rows[0] : rows[rows.length - 1], false);
    } else if (!isFile && (e.key === 'Enter' || isSpace)) {
        e.preventDefault();
        _openBrowseDirRow(row);
    } else if (isFile && isSpace) {
        e.preventDefault();
        _toggleFileIdx(fileIdx);
        browseAnchorIdx = fileIdx;
        updateSelectionCounter();
    } else if (isFile && (e.ctrlKey || e.metaKey) && (e.key === 'a' || e.key === 'A')) {
        e.preventDefault();
        _selectAllFiles();
        browseAnchorIdx = 0;
        _setBrowseFocus((window._browsePaths || []).length - 1);
    } else if (isFile && e.key === 'Enter' && selectedFiles.length > 0) {
        e.preventDefault();
        selectBrowseFolder();
    }
}

/**
 * Footer state: the left line says what is about to be picked, the primary
 * button names it. In folder mode that is the directory you are standing in;
 * in file mode it is the count plus the total size, which is worth knowing
 * before committing a multi-gigabyte remux.
 */
function updateSelectionCounter() {
    const counter = document.getElementById('selection-counter');
    const selectBtn = document.getElementById('browse-select');
    if (!counter || !selectBtn) return;

    if (browseSelectionMode === 'folder') {
        counter.textContent = currentBrowsePath
            ? t('modal.browse_selecting', { path: currentBrowsePath }) : '';
        selectBtn.textContent = t('modal.browse_select_folder_btn');
        selectBtn.disabled = false;
        return;
    }

    const n = selectedFiles.length;
    if (n === 0) {
        counter.textContent = '';
        selectBtn.textContent = t('modal.browse_select_files_btn');
        selectBtn.disabled = true;
        return;
    }
    const bytes = selectedFiles.reduce(
        (sum, f) => sum + (typeof f.size === 'number' ? f.size : 0), 0);
    const size = formatFileSize(bytes);
    // Separate singular keys rather than "1 file(s)" — every language here has
    // a distinct singular, and the count is read on every pick.
    const one = n === 1;
    counter.textContent = size
        ? t(one ? 'modal.browse_one_selected_size' : 'modal.browse_n_selected_size', { n, size })
        : t(one ? 'modal.browse_one_selected'      : 'modal.browse_n_selected',      { n });
    selectBtn.textContent = t(one ? 'modal.browse_select_one' : 'modal.browse_select_n', { n });
    selectBtn.disabled = false;
}

// F12: if the picker was showing hidden entries and the user chose a path with
// a dot-segment, tick "Include hidden" so the scan can actually see the
// selection (the scanner skips dot-files unless asked).
function _maybeEnableHiddenScan(paths) {
    if (!_browseShowHidden()) return;
    const hasHidden = paths.some(p => String(p).split('/')
        .some(seg => seg.length > 1 && seg.startsWith('.') && seg !== '..'));
    if (hasHidden) {
        const cb = document.getElementById('include-hidden');
        if (cb) cb.checked = true;
    }
}

function selectBrowseFolder() {
    if (browseSelectionMode === 'folder') {
        setScanPaths([currentBrowsePath]);
        _maybeEnableHiddenScan([currentBrowsePath]);
        browseModal.classList.add('hidden');
    } else if (browseSelectionMode === 'files' && selectedFiles.length > 0) {
        // Set scan path and auto-scan immediately — no extra click needed
        setScanPaths(selectedFiles.map(f => f.path));
        _maybeEnableHiddenScan(selectedFiles.map(f => f.path));
        browseModal.classList.add('hidden');
        scanFolder();   // ← auto-trigger
    } else {
        showStatus(t('status.browse_select_required'), 'error');
    }
}

// Wire the delegated file-row click handler and the keyboard listener once.
// File rows carry data-fidx (no inline onclick) so Shift/Ctrl modifiers reach
// onBrowseFileClick; directory rows keep their own inline navigateDir handler.
(function initBrowseInput() {
    const list = document.getElementById('browse-list');
    if (list) {
        list.addEventListener('click', (e) => {
            // Directory rows used to carry an inline onclick with an index;
            // both kinds now go through this one delegated handler.
            const dir = e.target.closest('.b-row.dir');
            if (dir && list.contains(dir)) {
                _openBrowseDirRow(dir);
                return;
            }
            const row = e.target.closest('.b-row.file');
            if (!row || !list.contains(row)) return;
            const idx = parseInt(row.dataset.fidx, 10);
            if (!Number.isNaN(idx)) onBrowseFileClick(e, idx);
        });
    }
    // Mode toggle + navigation, previously inline onclick attributes.
    document.getElementById('browse-mode-folder')
        ?.addEventListener('click', () => updateBrowseSelectionMode('folder'));
    document.getElementById('browse-mode-files')
        ?.addEventListener('click', () => updateBrowseSelectionMode('files'));
    document.getElementById('browse-back')?.addEventListener('click', browseBack);
    document.getElementById('browse-home')
        ?.addEventListener('click', () => navigateDir(_getDefaultBrowsePath()));
    document.getElementById('browse-root')?.addEventListener('click', () => navigateDir('/'));
    document.addEventListener('keydown', onBrowseKeydown);

    // "Show hidden" toggle: persist the choice and reload the current directory.
    const hiddenCb = document.getElementById('browse-show-hidden');
    if (hiddenCb) {
        hiddenCb.addEventListener('change', () => {
            localStorage.setItem('amm_browse_show_hidden', hiddenCb.checked ? '1' : '0');
            if (currentBrowsePath) loadBrowseDirectory(currentBrowsePath);
        });
    }
})();

// ═══ History Modal ═══
async function openHistoryModal() {
    historyModal.classList.remove('hidden');
    loadHistory();
}

/** Small DOM helper — history rows carry filesystem paths and are never
 *  assembled as HTML strings. */
function _hmEl(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
}

/** Directory of a path, trailing slash kept ('' when there is none). */
function _hmDir(p) {
    const i = (p || '').lastIndexOf('/');
    return i >= 0 ? p.slice(0, i + 1) : '';
}
const _hmBase = (p) => (p || '').split('/').pop();

/** The single value of a set, or '' when the set isn't unanimous. */
function _hmOnly(set) {
    return set.size === 1 ? [...set][0] : '';
}

/**
 * Batch header summary: "3 moved", "2 moved · 1 failed", "1 copied".
 * Actions with no dedicated string (dedupe_trash, …) fall back to "{n} × name".
 */
function _hmSummary(entries) {
    const KEYS = { move: 'history.n_moved', copy: 'history.n_copied',
                   hardlink: 'history.n_hardlinked', symlink: 'history.n_symlinked' };
    const counts = new Map();
    let failed = 0;
    entries.forEach(e => {
        if (!e.success) { failed++; return; }
        counts.set(e.action, (counts.get(e.action) || 0) + 1);
    });
    const parts = [...counts].map(([action, n]) => (KEYS[action]
        ? t(KEYS[action], { n })
        : t('history.n_other', { n, action })));
    if (failed) parts.push(t('history.n_failed', { n: failed }));
    return parts.join(' · ');
}

/**
 * Consecutive entries sharing a timestamp came from one rename batch. Grouping
 * them is presentation only — computed here from data already in the response,
 * with Revert still targeting a single entry.
 */
function _hmGroup(entries) {
    const groups = [];
    entries.forEach(e => {
        const last = groups[groups.length - 1];
        if (last && last.when === e.timestamp) last.entries.push(e);
        else groups.push({ when: e.timestamp, entries: [e] });
    });
    return groups;
}

/**
 * Render one batch. When every path in it shares a folder (or moves from one
 * folder to one other), that folder is printed once in the header and the rows
 * show bare filenames; otherwise rows keep their full paths, so a directory
 * change is never hidden.
 */
function _hmRenderGroup(group) {
    const box = _hmEl('div', 'hm-group');
    const head = _hmEl('div', 'hm-ghead');
    head.appendChild(_hmEl('span', 'hm-when', group.when));
    head.appendChild(_hmEl('span', 'hm-what', _hmSummary(group.entries)));

    const oldDirs = new Set(), newDirs = new Set();
    group.entries.forEach(e => {
        oldDirs.add(_hmDir(e.old_path));
        if (e.success && e.new_path) newDirs.add(_hmDir(e.new_path));
    });
    const from = _hmOnly(oldDirs);
    const to   = newDirs.size ? _hmOnly(newDirs) : from;
    let collapse = '';
    if (from && to && from === to) {
        collapse = from;
        head.appendChild(_hmEl('span', 'hm-where', `${t('preview_modal.folder_label')} ${from}`));
    } else if (from && to) {
        collapse = from;   // both sides are single folders — names alone suffice
        head.appendChild(_hmEl('span', 'hm-where', `${from} → ${to}`));
    }
    box.appendChild(head);

    group.entries.forEach(e => {
        // Collapse to bare names only when the name actually changed. A file
        // that moved folders keeping its name would otherwise render as
        // "dupe.mp4 → dupe.mp4" and read like a no-op; it keeps full paths so
        // the move is visible in the row itself, not only in the header.
        const bare = collapse && (!e.success || _hmBase(e.old_path) !== _hmBase(e.new_path));
        const shown = (p) => (bare ? _hmBase(p) : (p || ''));

        const row = _hmEl('div', 'hm-row');
        row.appendChild(_hmEl('span', `hm-op op-${e.action}`, e.action));

        const paths = _hmEl('div', 'hm-paths');
        paths.appendChild(_hmEl('span', 'hm-from', shown(e.old_path)));
        const dest = _hmEl('span', 'hm-to', e.success ? shown(e.new_path) : t('history.not_completed'));
        if (!e.success) dest.classList.add('is-inert');
        paths.appendChild(dest);
        row.appendChild(paths);

        if (e.companions > 0) {
            row.appendChild(_hmEl('span', 'hm-comp', t('history.companions_chip', { n: e.companions })));
        }
        if (e.error) {
            const err = _hmEl('span', 'hm-err', e.error);
            err.title = e.error;
            row.appendChild(err);
        }
        if (e.revertible) {
            // class + data-id are what core.js's delegated click handler looks for
            const btn = _hmEl('button', 'glass-btn hm-revert history-revert-btn', t('history.revert'));
            btn.type = 'button';
            btn.dataset.id = e.id;
            row.appendChild(btn);
        }
        box.appendChild(row);
    });
    return box;
}

async function loadHistory() {
    const list = document.getElementById('history-list');
    const note = document.getElementById('history-note');
    const setMessage = (cls, text) => {
        list.replaceChildren(_hmEl('div', cls, text));
        if (note) note.hidden = true;
    };
    setMessage('hm-empty', t('browse.loading'));

    try {
        const response = await fetch('/api/history?limit=50');
        if (!response.ok) throw new Error('Failed to load history');

        const data = await response.json();

        // Grouped rename (F10): companion rows fold into the "+N companions"
        // chip on their primary (video) row — reverting it restores the set.
        const visible = data.entries.filter(e => !(e.group_id && !e.group_primary));
        if (visible.length === 0) {
            setMessage('hm-empty', t('history.no_entries'));
            return;
        }

        list.replaceChildren();
        _hmGroup(visible).forEach(g => list.appendChild(_hmRenderGroup(g)));
        if (note) note.hidden = false;

    } catch (error) {
        setMessage('hm-empty is-error', `${t('browse.error')} ${error.message}`);
    }
}

async function undoLastRename() {
    showConfirmModal(t('history.undo_confirm'), async () => {
        try {
            const response = await fetch('/api/history/undo', {method: 'POST'});
            if (!response.ok) throw new Error('Failed to undo');

            const data = await response.json();
            if (data.partial) {
                _showPartialRevert(t('history.undo'), data.group);
                loadHistory();
            } else if (data.success) {
                showToast(t('history.undo'), t('undo.success'), 'success');
                loadHistory();
            } else if (data.code === 'busy') {
                showToast(t('history.undo'), t('history.revert_busy'), 'info');
            } else {
                showToast(t('history.undo'), t('undo.none'), 'info');
            }

        } catch (error) {
            showToast(t('history.undo'), error.message, 'error');
        }
    });
}

/** Map a server revert `code` to a localised message. */
function _revertCodeMsg(code) {
    const map = {
        already_reverted: 'history.revert_already',
        source_exists:    'history.revert_source_exists',
        target_changed:   'history.revert_target_changed',
        source_missing:   'history.revert_source_missing',
        legacy_unverified: 'history.revert_legacy',
        not_revertible:   'history.revert_not_revertible',
        forbidden:        'history.revert_forbidden',
        busy:             'history.revert_busy',
        error:            'history.revert_error',
    };
    return t(map[code] || 'history.revert_error');
}

/** Some files of a group came back and some did not: say so, with the first reason. */
function _showPartialRevert(title, group) {
    const restored = group.filter(member => member.ok).length;
    const firstFailure = group.find(member => !member.ok);
    showToast(title,
              `${t('history.group_partial', { n: restored, total: group.length })} ${_revertCodeMsg(firstFailure.code)}`,
              'info', 10000);
}

/** Revert a single history entry by id (per-row Revert button). */
async function revertHistoryEntry(id, btnEl) {
    if (btnEl) { btnEl.disabled = true; btnEl.textContent = t('history.reverting'); }
    try {
        const resp = await fetch('/api/history/revert', {
            method:  'POST',
            headers: { 'Content-Type': 'application/json' },
            body:    JSON.stringify({ id }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
            showToast(t('history.revert_title'), data.detail || resp.statusText, 'error');
            return;
        }
        if (data.partial) {
            _showPartialRevert(t('history.revert_title'), data.group);
        } else if (data.success) {
            // Grouped revert (F10): report how many of the set came back.
            if (Array.isArray(data.group) && data.group.length > 1) {
                const ok = data.group.filter(g => g.ok).length;
                showToast(t('history.revert_title'),
                          t('history.group_reverted', { n: ok, total: data.group.length }),
                          'success');
            } else {
                showToast(t('history.revert_title'), t('history.reverted_ok'), 'success');
            }
        } else {
            showToast(t('history.revert_title'), _revertCodeMsg(data.code), 'info');
        }
        loadHistory();   // refresh — a successful revert adds an "undo" entry
    } catch (error) {
        showToast(t('history.revert_title'), error.message, 'error');
        if (btnEl) { btnEl.disabled = false; btnEl.textContent = t('history.revert'); }
    }
}

// ═══ Library Modal (catalog stats + duplicates) ═══
// Surfaces the catalog data that the backend already computes but nothing
// displayed: /api/catalog/stats (totals) and /api/catalog/duplicates (groups of
// identical or — with AMM_SCAN_PHASH — near-identical files). Read-only; the only
// action is dropping a copy from the current working list (never deletes on disk).
let _libraryGroups = [];   // last-fetched duplicate groups, for in-place re-render
let _libraryComplete = true;   // false when the server says a group may be missing

async function openLibraryModal() {
    document.getElementById('library-modal').classList.remove('hidden');
    const statsEl = document.getElementById('library-stats');
    const dupesEl  = document.getElementById('library-dupes');
    statsEl.innerHTML = `<div class="library-loading">${escapeHtml(t('library.loading'))}</div>`;
    dupesEl.innerHTML = '';

    try {
        const [statsResp, dupesResp] = await Promise.all([
            fetch('/api/catalog/stats'),
            fetch('/api/catalog/duplicates'),
        ]);
        if (!statsResp.ok || !dupesResp.ok) throw new Error(t('library.load_failed'));
        const stats = await statsResp.json();
        const report = await dupesResp.json();
        _libraryGroups = report.groups || [];
        _libraryComplete = report.complete !== false;

        statsEl.innerHTML = _libraryStatTiles(stats);
        _renderLibraryDupes();
    } catch (err) {
        statsEl.innerHTML = `<div class="library-error">${escapeHtml(err.message)}</div>`;
    }
}

function _libraryStatTiles(s) {
    // A count, or text such as a file size; shown as text either way.
    const tileHtml = (labelKey, value) => {
        const shown = typeof value === 'string' ? value : (Number(value) || 0);
        return `<div class="library-tile"><span class="library-tile-num">${escapeHtml(shown)}</span>` +
               `<span class="library-tile-label">${escapeHtml(t(labelKey))}</span></div>`;
    };
    let html = tileHtml('library.tracked', s.total)
             + tileHtml('library.organized', s.organized)
             + tileHtml('library.confirmed', s.confirmed)
             + tileHtml('library.duplicate_groups', s.duplicates);
    // F16: what AMM has learned/accumulated on disk + guarded maintenance.
    const st = s.stores;
    if (st) {
        html += `
            <div class="library-stores-row">
                <div class="library-stores-title">${escapeHtml(t('library.stores_title'))}</div>
                ${tileHtml('library.store_cache', st.match_cache.count)}
                ${tileHtml('library.store_aliases', st.aliases.count)}
                ${tileHtml('library.store_history', st.history.count)}
                ${/* F3: embeds recorded in the durable audit trail */ ''}
                ${st.embed_log ? tileHtml('library.store_embeds', st.embed_log.count) : ''}
                ${tileHtml('library.store_thumbs', formatFileSize(st.thumbnails.bytes))}
                <div class="library-maint-btns">
                    <button class="glass-btn" id="library-clear-cache">🧹 ${escapeHtml(t('library.clear_cache'))}</button>
                    <button class="glass-btn" id="library-clear-thumbs">🧹 ${escapeHtml(t('library.clear_thumbs'))}</button>
                </div>
            </div>`;
    }
    return html;
}

// F16: guarded maintenance actions. Both endpoints take ZERO parameters —
// nothing user-controllable reaches the server; the confirm modal is the guard.
function _libraryMaintenance(kind) {
    const isCache = kind === 'cache';
    showConfirmModal(
        t(isCache ? 'library.clear_cache_confirm' : 'library.clear_thumbs_confirm'),
        async () => {
            try {
                const res = await fetch(
                    isCache ? '/api/maintenance/clear-match-cache'
                            : '/api/maintenance/clear-thumbnails',
                    { method: 'POST' });
                const j = await res.json();
                if (!res.ok) throw new Error(j.detail || res.status);
                showToast(t('nav.library'),
                    isCache ? t('library.clear_cache_done', { n: j.removed })
                            : t('library.clear_thumbs_done', { size: formatFileSize(j.freed_bytes) }),
                    'success');
                openLibraryModal();   // re-fetch + re-render with post-clear numbers
            } catch (err) {
                showToast(t('nav.library'), String(err.message || err), 'error');
            }
        });
}

// A duplicate path is only "removable" here if it's actually in the current
// scan/match working list — otherwise Remove would be a confusing no-op, so we
// omit the button and leave the row informational.
function _isInWorkingList(path) {
    try {
        return (typeof matchedResults !== 'undefined' &&
                matchedResults.some(r => r.original && r.original.path === path))
            || (typeof scannedFiles !== 'undefined' &&
                scannedFiles.some(f => f.path === path));
    } catch (_) { return false; }
}

function _renderLibraryDupes() {
    const dupesEl = document.getElementById('library-dupes');
    const incomplete = _libraryComplete
        ? ''
        : `<div class="library-empty">${escapeHtml(t('library.dupes_incomplete'))}</div>`;
    if (!_libraryGroups.length) {
        dupesEl.innerHTML = incomplete || `<div class="library-empty">${escapeHtml(t('library.dupes_none'))}</div>`;
        return;
    }
    dupesEl.innerHTML = incomplete + _libraryGroups.map((g, gi) => {
        const kindLabel = g.kind === 'phash' ? t('library.similar') : t('library.identical');
        const paths = g.paths || [];
        const sizes = g.sizes || [];
        const rowsHtml = paths.map((p, i) => {
            const size = formatFileSize(sizes[i]);
            const removeButtonHtml = _isInWorkingList(p)
                ? `<button class="glass-btn library-remove" data-path="${escapeHtml(p)}">✕ ${escapeHtml(t('match.remove'))}</button>`
                : '';
            return `<div class="library-dupe-row">
                        <span class="library-dupe-path" title="${escapeHtml(p)}">${escapeHtml(p)}</span>
                        <span class="library-dupe-size">${escapeHtml(size)}</span>
                        ${removeButtonHtml}
                    </div>`;
        }).join('');
        // Resolve (F16) is offered ONLY for same-fingerprint groups — pHash groups
        // are different encodes of the same scene, not safe to auto-reclaim.
        // The fingerprint is sampled, so these are candidates until the server
        // compares whole files on Resolve.
        const resolveButtonHtml = g.kind === 'oshash' && paths.length > 1
            ? `<button class="glass-btn library-resolve-btn" data-group="${gi}">${escapeHtml(t('library.resolve'))}</button>`
            : '';
        return `<div class="glass-panel library-group" data-group="${gi}">
                    <div class="library-group-head">
                        <span class="library-group-kind library-kind-${escapeHtml(g.kind)}">${escapeHtml(kindLabel)}</span>
                        <span class="library-group-count">${escapeHtml(t('library.copies', { n: g.count }))}</span>
                        ${resolveButtonHtml}
                    </div>
                    ${rowsHtml}
                    <div class="library-resolve-panel" id="resolve-panel-${gi}" hidden></div>
                </div>`;
    }).join('');
}

// ── Duplicate resolution (F16) ────────────────────────────────────────────────

/** Open the inline Resolve panel for group `gi`: keep-radios (largest
 *  pre-selected), mode select, live savings line, and — for delete — a typed
 *  confirmation word gating the button. */
function _openResolvePanel(gi) {
    const g = _libraryGroups[gi];
    const panel = document.getElementById(`resolve-panel-${gi}`);
    if (!g || !panel) return;
    const paths = g.paths || [];
    const sizes = g.sizes || [];
    let largest = 0;
    sizes.forEach((s, i) => { if ((s || 0) > (sizes[largest] || 0)) largest = i; });

    const radiosHtml = paths.map((p, i) => `
        <label class="library-resolve-row">
            <input type="radio" name="resolve-keep-${gi}" value="${escapeHtml(p)}" ${i === largest ? 'checked' : ''}>
            <span class="library-dupe-path" title="${escapeHtml(p)}">${escapeHtml(p)}</span>
            <span class="library-dupe-size">${escapeHtml(formatFileSize(sizes[i]))}</span>
        </label>`).join('');

    const word = t('library.resolve_confirm_word');
    panel.innerHTML = `
        <div class="library-resolve-keep-label">${escapeHtml(t('library.resolve_verify_note'))}</div>
        <div class="library-resolve-keep-label">${escapeHtml(t('library.resolve_keep'))}</div>
        ${radiosHtml}
        <div class="library-resolve-controls">
            <select class="glass-input resolve-mode" id="resolve-mode-${gi}">
                <option value="hardlink">${escapeHtml(t('library.resolve_hardlink'))}</option>
                <option value="delete">${escapeHtml(t('library.resolve_delete'))}</option>
            </select>
            <span class="library-resolve-savings" id="resolve-savings-${gi}"></span>
        </div>
        <div class="library-resolve-confirm" id="resolve-confirm-wrap-${gi}" hidden>
            <input type="text" class="glass-input" id="resolve-confirm-${gi}"
                   placeholder="${escapeHtml(word)}" autocomplete="off" spellcheck="false">
        </div>
        <div class="library-resolve-actions">
            <button class="btn btn-secondary resolve-cancel" data-group="${gi}">${escapeHtml(t('settings.cancel'))}</button>
            <button class="btn btn-primary resolve-go" id="resolve-go-${gi}" data-group="${gi}">${escapeHtml(t('library.resolve'))}</button>
        </div>`;
    panel.hidden = false;

    const update = () => {
        const keep = panel.querySelector(`input[name="resolve-keep-${gi}"]:checked`)?.value;
        const keepIdx = paths.indexOf(keep);
        const savings = sizes.reduce((a, s, i) => a + (i === keepIdx ? 0 : (s || 0)), 0);
        document.getElementById(`resolve-savings-${gi}`).textContent =
            t('library.resolve_savings', { size: formatFileSize(savings) });
        const mode = document.getElementById(`resolve-mode-${gi}`).value;
        const wrap = document.getElementById(`resolve-confirm-wrap-${gi}`);
        wrap.hidden = mode !== 'delete';
        const goBtn = document.getElementById(`resolve-go-${gi}`);
        const typed = (document.getElementById(`resolve-confirm-${gi}`)?.value || '').trim();
        goBtn.disabled = mode === 'delete' && typed !== word;
    };
    panel.addEventListener('change', update);
    panel.addEventListener('input', update);
    update();
}

const RESOLVE_ERROR_KEYS = {
    not_same_fs: 'library.resolve_not_same_fs',
    busy: 'library.resolve_busy',
    hash_mismatch: 'library.resolve_not_identical',
    hash_failed: 'library.resolve_unreadable',
    not_regular_file: 'library.resolve_not_regular',
    changed_during_verify: 'library.resolve_changed',
};

async function _resolveGroup(gi) {
    const g = _libraryGroups[gi];
    const panel = document.getElementById(`resolve-panel-${gi}`);
    if (!g || !panel) return;
    const keep = panel.querySelector(`input[name="resolve-keep-${gi}"]:checked`)?.value;
    if (!keep) return;
    const mode = document.getElementById(`resolve-mode-${gi}`).value;
    const remove = (g.paths || []).filter(p => p !== keep);
    const goBtn = document.getElementById(`resolve-go-${gi}`);
    goBtn.disabled = true;
    try {
        const resp = await fetch('/api/catalog/resolve-duplicates', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ keep, remove, mode }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
            const detail = data.detail || {};
            const code = typeof detail === 'object' ? detail.code : null;
            const localizedCode = RESOLVE_ERROR_KEYS[code];
            const fallback = typeof detail === 'string' ? detail : (code || resp.statusText);
            const msg = localizedCode ? t(localizedCode) : fallback;
            showToast(t('library.resolve'), msg, 'error', 8000);
            return;
        }
        const resolved = (data.results || []).filter(r => r.ok).length;
        const size = formatFileSize(data.freed_bytes || 0);
        const summary = data.success
            ? t('library.resolve_done', { size })
            : t('library.resolve_partial', { done: resolved, total: remove.length, size });
        showToast(t('library.resolve'), summary, data.success ? 'success' : 'error', 8000);
        openLibraryModal();   // re-fetch stats + groups; resolved group disappears
    } catch (err) {
        showToast(t('library.resolve'), err.message, 'error', 8000);
    } finally {
        goBtn.disabled = false;
    }
}

// Delegated Remove handler: drop the chosen copy from the working list (reuses
// match.js:removeMatchedFile — hides it from the app, never deletes on disk),
// then re-render so the button disappears for the now-removed path.
(function initLibraryInput() {
    document.getElementById('library-stats')?.addEventListener('click', (e) => {
        if (e.target.closest('#library-clear-cache'))  { _libraryMaintenance('cache');  return; }
        if (e.target.closest('#library-clear-thumbs')) { _libraryMaintenance('thumbs'); return; }
    });
    const dupes = document.getElementById('library-dupes');
    if (!dupes) return;
    dupes.addEventListener('click', (e) => {
        const resolveBtn = e.target.closest('.library-resolve-btn');
        if (resolveBtn) { _openResolvePanel(Number(resolveBtn.dataset.group)); return; }
        const cancelBtn = e.target.closest('.resolve-cancel');
        if (cancelBtn) {
            const panel = document.getElementById(`resolve-panel-${cancelBtn.dataset.group}`);
            if (panel) { panel.hidden = true; panel.innerHTML = ''; }
            return;
        }
        const goBtn = e.target.closest('.resolve-go');
        if (goBtn && !goBtn.disabled) { _resolveGroup(Number(goBtn.dataset.group)); return; }
        const btn = e.target.closest('.library-remove');
        if (!btn || !btn.dataset.path) return;
        if (typeof removeMatchedFile === 'function') removeMatchedFile(btn.dataset.path);
        _renderLibraryDupes();
    });
})();

