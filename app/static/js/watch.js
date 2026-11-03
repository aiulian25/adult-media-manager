/* ═══ Watched folders and the review inbox (R02) ═══
   The server polls watched folders and keeps new videos, once they have stopped
   changing, in an inbox. "Inbox · N" beside Scan reviews them: they are scanned
   like any file list and start a saved review workspace (R03); nothing is
   renamed or moved until the user does it there. Folders are managed in
   Settings → Watched folders. */

const WATCH_REFRESH_MS = 30000;
const WATCH_API = '/api/watch';
// A file list is passed to the scan comma-separated, so a path containing a
// comma cannot travel that way; such files stay in the inbox.
const SCAN_LIST_SEPARATOR = ',';

async function _watchRequest(url, body) {
    const settings = body === undefined ? undefined
        : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
    const response = await fetch(url, settings);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : response.statusText);
    return data;
}

function _watchShowInbox(count) {
    const button = document.getElementById('btn-inbox');
    if (!button) return;
    button.hidden = count === 0;
    document.getElementById('inbox-count').textContent = String(count);
    button.title = t('inbox.hint', { n: count });
}

function _watchRow(root) {
    const row = document.createElement('div');
    row.className = 'watch-row';
    const info = document.createElement('div');
    info.className = 'watch-info';
    const path = document.createElement('span');
    path.className = 'watch-path';
    path.textContent = root.path;
    path.title = root.path;
    const status = document.createElement('span');
    status.className = `watch-status is-${root.status}`;
    status.textContent = `${t('watch.status_' + root.status)} · ${t('watch.waiting', { n: root.inbox })}`;
    info.append(path, status);
    const pause = document.createElement('button');
    pause.type = 'button';
    pause.className = 'glass-btn';
    pause.textContent = t(root.paused ? 'watch.resume' : 'watch.pause');
    pause.addEventListener('click', () => _watchChange(`${WATCH_API}/roots/pause`, { path: root.path, paused: !root.paused }));
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'glass-btn';
    remove.textContent = t('watch.remove');
    remove.addEventListener('click', () => showConfirmModal(t('watch.remove_confirm', { path: root.path }),
        () => _watchChange(`${WATCH_API}/roots/remove`, { path: root.path })));
    row.append(info, pause, remove);
    return row;
}

function _watchRender(state) {
    _watchShowInbox(state.inbox);
    const list = document.getElementById('watch-list');
    if (!list) return;
    if (!state.roots.length) {
        const empty = document.createElement('span');
        empty.className = 'set-hint';
        empty.textContent = t('watch.none');
        list.replaceChildren(empty);
        return;
    }
    list.replaceChildren(...state.roots.map(_watchRow));
}

async function refreshWatch() {
    try {
        _watchRender(await _watchRequest(WATCH_API));
    } catch (_) {
        _watchShowInbox(0);   // watching unavailable: no inbox to offer
    }
}

async function _watchChange(url, body) {
    const error = document.getElementById('watch-error');
    error.textContent = '';
    try {
        _watchRender(await _watchRequest(url, body));
    } catch (failure) {
        error.textContent = failure.message;
    }
}

async function _watchAdd() {
    const input = document.getElementById('watch-path');
    const path = input.value.trim();
    if (!path) return;
    await _watchChange(`${WATCH_API}/roots`, { path });
    if (!document.getElementById('watch-error').textContent) input.value = '';
}

/** Take everything waiting in the inbox into a new review. */
async function reviewInbox() {
    if (_scanEventSource !== null) return;
    let items;
    try {
        items = (await _watchRequest(`${WATCH_API}/inbox`)).items;
    } catch (failure) {
        showToast(t('inbox.button'), failure.message, 'error');
        return;
    }
    const paths = items.map(item => item.path).filter(path => !path.includes(SCAN_LIST_SEPARATOR));
    const left = items.length - paths.length;
    if (left) showToast(t('inbox.button'), t('inbox.skipped_comma', { n: left }), 'info');
    if (!paths.length) {
        refreshWatch();
        return;
    }
    scanPath.value = paths.join(SCAN_LIST_SEPARATOR);
    await _watchRequest(`${WATCH_API}/inbox/claim`, { paths });
    refreshWatch();
    await scanFolder();
}

(function initWatch() {
    document.getElementById('btn-inbox')?.addEventListener('click', reviewInbox);
    document.getElementById('watch-add')?.addEventListener('click', _watchAdd);
    document.getElementById('watch-path')?.addEventListener('keydown', event => {
        if (event.key === 'Enter') _watchAdd();
    });
    window.addEventListener('focus', refreshWatch);
    setInterval(refreshWatch, WATCH_REFRESH_MS);
    _i18nReady.then(refreshWatch);
})();
