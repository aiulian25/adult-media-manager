/* ═══ Backup and restore (R11) ═══
   Settings → Backup and restore. A backup is the app's own records, never the
   videos. A restore is reviewed first: versions, the media folders the backup
   refers to and whether they exist here, and each store's records now and after.
   The server saves the current state before restoring, so a restore can be
   undone by restoring that backup. */

const BACKUP_API = '/api/backups';

async function _backupRequest(url, settings) {
    const response = await fetch(url, settings);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : response.statusText);
    return data;
}

function _backupPost(path, body) {
    return _backupRequest(`${BACKUP_API}${path}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
}

function _backupError(error) {
    showToast(t('backup.title'), error.message, 'error', 8000);
}

function _backupElement(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
}

function _backupButton(label, onClick) {
    const button = _backupElement('button', 'glass-btn', label);
    button.type = 'button';
    button.addEventListener('click', onClick);
    return button;
}

function _backupMeta(entry) {
    if (entry.problem) return t('backup.damaged', { reason: entry.problem });
    const date = new Date(entry.created_at * 1000).toLocaleString();
    const meta = t('backup.meta', { date, size: formatFileSize(entry.size), version: entry.app_version });
    return entry.secrets_included ? `${meta} · ${t('backup.with_keys')}` : meta;
}

function _backupRow(entry) {
    const row = _backupElement('div', 'watch-row');
    const info = _backupElement('div', 'watch-info');
    const name = _backupElement('span', 'watch-path', entry.name);
    name.title = entry.name;
    info.append(name, _backupElement('span', `watch-status${entry.problem ? ' is-unavailable' : ''}`, _backupMeta(entry)));
    const download = _backupElement('a', 'glass-btn', t('backup.download'));
    download.href = `${BACKUP_API}/${encodeURIComponent(entry.name)}`;
    download.download = entry.name;
    row.append(info, download);
    if (!entry.problem) row.appendChild(_backupButton(t('backup.review'), () => previewRestore(entry.name)));
    row.appendChild(_backupButton(t('backup.delete'), () => showConfirmModal(
        t('backup.delete_confirm', { name: entry.name }),
        () => _backupPost('/delete', { name: entry.name }).then(refreshBackups, _backupError))));
    return row;
}

async function refreshBackups() {
    const list = document.getElementById('backup-list');
    if (!list) return;
    try {
        const state = await _backupRequest(BACKUP_API);
        list.replaceChildren(...(state.backups.length ? state.backups.map(_backupRow)
            : [_backupElement('span', 'set-hint', t('backup.none'))]));
    } catch (error) {
        list.replaceChildren(_backupElement('span', 'field-error', error.message));
    }
}

async function createBackup() {
    const button = document.getElementById('backup-create');
    button.disabled = true;
    try {
        const created = await _backupPost('', { include_secrets: document.getElementById('backup-keys').checked });
        showToast(t('backup.title'), t('backup.created', { name: created.name }), 'success', 4000);
        await refreshBackups();
    } catch (error) {
        _backupError(error);
    } finally {
        button.disabled = false;
    }
}

async function uploadBackup(file) {
    try {
        const added = await _backupRequest(`${BACKUP_API}/upload`, {
            method: 'POST', headers: { 'Content-Type': 'application/zip' }, body: file });
        showToast(t('backup.title'), t('backup.uploaded', { name: added.name }), 'success', 4000);
        await refreshBackups();
        await previewRestore(added.name);
    } catch (error) {
        _backupError(error);
    }
}

function _backupStoreTable(stores) {
    const table = _backupElement('table', 'backup-stores');
    const head = table.createTHead().insertRow();
    [t('backup.store'), t('backup.now'), t('backup.after')].forEach(label => head.appendChild(_backupElement('th', '', label)));
    const body = table.createTBody();
    stores.forEach(store => {
        const row = body.insertRow();
        row.className = store.current === store.restored ? '' : 'is-changed';
        [store.store, String(store.current), String(store.restored)].forEach(value => row.insertCell().textContent = value);
    });
    return table;
}

function _backupRootLine(root) {
    const notes = [];
    if (!root.present) notes.push(t('backup.root_missing'));
    if (!root.allowed) notes.push(t('backup.root_not_allowed'));
    const line = _backupElement('li', notes.length ? 'is-missing' : '', t('backup.root_line', { path: root.path, n: root.records }));
    if (notes.length) line.appendChild(_backupElement('span', 'up-tiny', ` · ${notes.join(' · ')}`));
    return line;
}

async function previewRestore(name) {
    const panel = document.getElementById('backup-preview');
    let plan;
    try {
        plan = await _backupPost('/preview', { name });
    } catch (error) {
        _backupError(error);
        return;
    }
    const parts = [
        _backupElement('h5', 'backup-preview-title', t('backup.preview_title', { name })),
        _backupElement('p', 'set-hint', t('backup.versions', { archive: plan.app_version, current: plan.current_version })),
        _backupElement('p', 'set-hint', t(plan.secrets_included ? 'backup.keys_note_with' : 'backup.keys_note_without')),
    ];
    plan.problems.forEach(problem => parts.push(_backupElement('p', 'field-error', problem)));
    if (!plan.signed) parts.push(_backupElement('p', 'field-error', t('backup.unsigned')));
    if (plan.roots.length) {
        parts.push(_backupElement('p', 'set-label', t('backup.roots')));
        const roots = _backupElement('ul', 'backup-roots');
        roots.append(...plan.roots.map(_backupRootLine));
        parts.push(roots);
    }
    parts.push(_backupStoreTable(plan.stores));
    if (plan.sidecar_copies) parts.push(_backupElement('p', 'set-hint', t('backup.sidecars', { n: plan.sidecar_copies })));
    if (plan.busy) parts.push(_backupElement('p', 'field-error', t('backup.busy')));
    // An archive this app didn't sign here is restored only after the user says they trust it.
    const confirmation = t(plan.signed ? 'backup.restore_confirm' : 'backup.restore_confirm_unsigned');
    const restore = _backupButton(t('backup.restore'),
                                  () => showConfirmModal(confirmation, () => _restore(name, !plan.signed)));
    restore.id = 'backup-restore';
    restore.disabled = plan.problems.length > 0 || plan.busy;
    parts.push(restore);
    panel.replaceChildren(...parts);
    panel.hidden = false;
}

async function _restore(name, trustUnsigned) {
    try {
        const outcome = await _backupPost('/restore', { name, trust_unsigned: trustUnsigned });
        showToast(t('backup.title'), t('backup.restored', { name: outcome.rollback }), 'success', 8000);
        document.getElementById('backup-preview').hidden = true;
        await Promise.all([refreshBackups(), refreshWatch()]);
    } catch (error) {
        _backupError(error);
    }
}

(function initBackup() {
    document.getElementById('backup-create')?.addEventListener('click', createBackup);
    const file = document.getElementById('backup-file');
    document.getElementById('backup-upload')?.addEventListener('click', () => file.click());
    file?.addEventListener('change', () => {
        if (file.files[0]) uploadBackup(file.files[0]);
        file.value = '';
    });
})();
