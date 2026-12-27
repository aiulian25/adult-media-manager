/* ═══ Saved review workspaces (R03) ═══
   The review on screen — scanned files, matches, alternatives, edits, selection
   and order — is saved to the server while it changes, so a refresh or restart
   loses nothing. A new scan starts a new workspace; "Continue review" opens one.

   Every few seconds the whole review is compared with what was last saved,
   rather than hooking every action that can change it: one check covers all of
   them, including ones added later. The comparison serializes the review, so it
   runs only when something was touched since the last one (reviewEdits, core.js):
   an open review nobody is working on costs nothing. It also waits for a pause
   in the editing, so a run of quick changes is saved once. Nothing is saved
   while a scan or match is still adding results.

   Each save names the revision it was based on. If another tab saved first the
   server refuses, and this tab stops saving and asks which version to keep. */

const REVIEW_AUTOSAVE_MS = 3000;
// A change is saved once editing has paused this long, so a run of quick
// decisions costs one save, not one every few seconds...
const REVIEW_QUIET_MS = 1500;
// ...and at the latest this long after the first change not yet saved.
const REVIEW_MAX_WAIT_MS = 15000;
const REVIEW_API = '/api/review-sessions';
const REVIEW_CONFLICT_CODE = 'revision_conflict';
const REVIEW_HTTP_CONFLICT = 409;
const REVIEW_HTTP_NOT_FOUND = 404;
const REVIEW_STALE_TOAST_MS = 12000;
// Values the page derives while showing a review. Saving them would make merely
// viewing a review count as a change, and two tabs showing it would conflict.
const REVIEW_DERIVED_KEYS = new Set(['_preview_name', '_preview_same', '_preview_key', '_flash_performer']);

let _review = null;          // { id, name, revision } of the workspace this page saves to
let _reviewSavedJson = '';   // the review as last saved, so unchanged reviews are not re-sent
let _reviewConflict = false; // another tab saved first; saving waits for the user's choice
let _reviewSaving = false;
let _reviewComparedEdits = -1;   // reviewEdits when the review was last found saved
let _reviewUnsavedSince = 0;     // when the autosave first saw a change it has not saved yet

function _reviewState() {
    return {
        scan_path: scanPath.value,
        scan_paths: pickedScanPaths,
        scanned_files: scannedFiles,
        selected_scanned: [...selectedScannedIndices],
        matched_results: matchedResults,
        selected_matches: [...selectedMatchIndices],
        match_filter: matchFilter,
    };
}

function _reviewJson(state) {
    return JSON.stringify(state, (key, value) => (REVIEW_DERIVED_KEYS.has(key) ? undefined : value));
}

function _reviewBusy() {
    return _scanEventSource !== null || _matchInProgress;
}

function _reviewDefaultName(state) {
    const first = firstScanPath(state.scan_path).replace(/\/+$/, '');
    const name = first.slice(first.lastIndexOf('/') + 1) || t('review.untitled');
    return `${name} · ${new Date().toLocaleString()}`;
}

async function _reviewRequest(url, settings) {
    const response = await fetch(url, settings);
    const body = await response.json().catch(() => ({}));
    return { response, body };
}

function _reviewErrorText(body, response) {
    const detail = body && body.detail;
    return typeof detail === 'string' ? detail : response.statusText;
}

/** Detach from the current workspace: the next change starts a new one. */
function _reviewDetach() {
    _review = null;
    _reviewSavedJson = '';
    _reviewConflict = false;
    _reviewRenderStatus();
}

/** Whether changes are still coming in: the last one is recent, and the first one
 *  not yet saved has not waited too long. */
function _reviewStillEditing() {
    const now = Date.now();
    if (!_reviewUnsavedSince) _reviewUnsavedSince = now;
    const paused = now - reviewEditedAt >= REVIEW_QUIET_MS;
    const waitedTooLong = now - _reviewUnsavedSince >= REVIEW_MAX_WAIT_MS;
    return !paused && !waitedTooLong;
}

/** The review as it stood at `edits` is what is saved; nothing is waiting. */
function _reviewSettled(edits) {
    _reviewComparedEdits = edits;
    _reviewUnsavedSince = 0;
}

async function _reviewAutosave() {
    // A scan or match adds results without anyone touching the page: what it
    // left is compared once it has finished.
    if (_reviewBusy()) markReviewChanged();
    if (_reviewSaving || _reviewConflict || _reviewBusy()) return;
    // Read before serializing: a change made while the save is under way leaves
    // the count ahead, so the next tick compares again and saves it.
    const edits = reviewEdits;
    if (edits === _reviewComparedEdits) return;
    if (_reviewStillEditing()) return;
    const state = _reviewState();
    const empty = state.scanned_files.length === 0 && state.matched_results.length === 0;
    if (empty && !_review) return;
    const json = _reviewJson(state);
    if (json === _reviewSavedJson) {
        _reviewSettled(edits);
        return;
    }
    _reviewSaving = true;
    try {
        if (_review) await _reviewSaveRevision(json);
        else await _reviewCreate(state, json);
        // Only what was really saved counts as compared: a refused or failed
        // save is tried again.
        if (json === _reviewSavedJson) _reviewSettled(edits);
    } catch (error) {
        _reviewRenderStatus(t('review.save_failed', { message: error.message }));
    } finally {
        _reviewSaving = false;
    }
}

async function _reviewCreate(state, json, name = _reviewDefaultName(state)) {
    const { response, body } = await _reviewRequest(REVIEW_API, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, state: JSON.parse(json) }),
    });
    if (!response.ok) throw new Error(_reviewErrorText(body, response));
    _review = { id: body.id, name: body.name, revision: body.revision };
    _reviewSavedJson = json;
    _reviewConflict = false;
    _reviewRenderStatus();
    _reviewRefreshContinue();
}

async function _reviewSaveRevision(json) {
    const { response, body } = await _reviewRequest(`${REVIEW_API}/${_review.id}`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ revision: _review.revision, state: JSON.parse(json) }),
    });
    const conflict = response.status === REVIEW_HTTP_CONFLICT && body.detail && body.detail.code === REVIEW_CONFLICT_CODE;
    if (conflict) {
        _reviewConflict = true;
        _reviewRenderStatus();
        return;
    }
    if (response.status === REVIEW_HTTP_NOT_FOUND) {   // deleted elsewhere: keep the work as a new one
        _reviewDetach();
        await _reviewCreate(JSON.parse(json), json);
        return;
    }
    if (!response.ok) throw new Error(_reviewErrorText(body, response));
    _review.revision = body.revision;
    _reviewSavedJson = json;
    _reviewRenderStatus();
}

/** Put a saved review on screen. Files changed or gone since it was saved lose
 *  their match, so a replaced file never inherits the decision made for the old one. */
function _reviewApply(state, stale) {
    setScanPaths(state.scan_paths && state.scan_paths.length ? state.scan_paths : [state.scan_path || '']);
    scannedFiles = state.scanned_files || [];
    matchedResults = state.matched_results || [];
    matchFilter = state.match_filter || 'all';
    matchedResults.forEach(result => {
        if (!result.match || !stale.has(result.original && result.original.path)) return;
        result.stale_match = result.match;
        result.match = null;
        result.review_stale = true;
    });
    selectedScannedIndices = new Set((state.selected_scanned || [])
        .filter(i => scannedFiles[i] && !stale.has(scannedFiles[i].path)));
    selectedMatchIndices = new Set((state.selected_matches || []).filter(i => matchedResults[i] && matchedResults[i].match));
    _scanDecided = scannedFiles.length;
    _scanExpandedLists.clear();

    if (matchedResults.length) displayMatches(false);
    else if (scannedFiles.length) displayScannedFiles();
    else _renderEmptyState('🎬', t('home.empty_title'), t('home.empty_subtitle'));
    btnMatch.disabled = scannedFiles.length === 0;
    if (stale.size) {
        showToast(t('review.stale_title'), t('review.stale_body', { n: stale.size }), 'info', REVIEW_STALE_TOAST_MS);
    }
}

async function openReview(id) {
    const { response, body } = await _reviewRequest(`${REVIEW_API}/${encodeURIComponent(id)}`);
    if (!response.ok) {
        showToast(t('review.title'), t('review.open_failed', { message: _reviewErrorText(body, response) }), 'error');
        return;
    }
    _reviewSavedJson = _reviewJson(body.state);   // changes made by the reconciliation below are saved
    _review = { id: body.id, name: body.name, revision: body.revision };
    _reviewConflict = false;
    _reviewApply(body.state, new Set(body.stale || []));
    _reviewRenderStatus();
}

/** Conflict choice: someone else's newer version replaces what is on screen. */
async function _reviewLoadLatest() {
    await openReview(_review.id);
}

/** Conflict choice: what is on screen is kept, as a workspace of its own. */
async function _reviewKeepCopy() {
    const state = _reviewState();
    const name = `${_review.name} · ${t('review.copy_suffix')}`;
    _reviewDetach();
    try {
        await _reviewCreate(state, _reviewJson(state), name);
    } catch (error) {
        _reviewRenderStatus(t('review.save_failed', { message: error.message }));
    }
}

function _reviewRenderStatus(message = '') {
    const status = document.getElementById('review-status');
    if (!status) return;
    status.replaceChildren();
    status.classList.toggle('is-conflict', _reviewConflict && !message);
    status.hidden = !(message || _review);
    if (status.hidden) return;
    const text = document.createElement('span');
    status.appendChild(text);
    if (message) { text.textContent = message; return; }
    if (!_reviewConflict) {
        text.textContent = t('review.status_saved', {
            name: _review.name, time: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) });
        return;
    }
    text.textContent = t('review.conflict');
    for (const [key, action] of [['review.load_latest', _reviewLoadLatest], ['review.keep_copy', _reviewKeepCopy]]) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'glass-btn';
        button.textContent = t(key);
        button.addEventListener('click', action);
        status.appendChild(button);
    }
}

// ── "Continue review" picker ─────────────────────────────────────────────────

async function _reviewList() {
    const { response, body } = await _reviewRequest(REVIEW_API);
    return response.ok ? body.sessions : [];
}

async function _reviewRefreshContinue() {
    const button = document.getElementById('btn-continue-review');
    if (button) button.hidden = (await _reviewList()).length === 0;
}

function _reviewRow(session) {
    const row = document.createElement('div');
    row.className = 'review-row';
    const info = document.createElement('div');
    info.className = 'review-info';
    const name = document.createElement('b');
    name.textContent = session.name;
    const detail = document.createElement('span');
    detail.className = 'up-tiny';
    const saved = new Date(session.updated_at * 1000).toLocaleString();
    const current = _review && _review.id === session.id ? ` · ${t('review.current')}` : '';
    detail.textContent = `${t('review.counts', { files: session.files, matched: session.matched })} · ${
        t('review.saved_at', { time: saved })}${current}`;
    info.append(name, detail);
    const open = document.createElement('button');
    open.type = 'button';
    open.className = 'glass-btn btn-primary';
    open.textContent = t('review.open');
    open.addEventListener('click', async () => {
        document.getElementById('review-modal').classList.add('hidden');
        await openReview(session.id);
    });
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'glass-btn';
    remove.textContent = t('review.delete');
    remove.addEventListener('click', () => showConfirmModal(t('review.delete_confirm', { name: session.name }), async () => {
        await _reviewRequest(`${REVIEW_API}/${session.id}`, { method: 'DELETE' });
        if (_review && _review.id === session.id) _reviewDetach();
        await _reviewRenderPicker();
        _reviewRefreshContinue();
    }));
    row.append(info, open, remove);
    return row;
}

async function _reviewRenderPicker() {
    const list = document.getElementById('review-list');
    const sessions = await _reviewList();
    if (!sessions.length) {
        const empty = document.createElement('div');
        empty.className = 'library-empty';
        empty.textContent = t('review.none');
        list.replaceChildren(empty);
        return;
    }
    list.replaceChildren(...sessions.map(_reviewRow));
}

async function openReviewPicker() {
    await _reviewRenderPicker();
    document.getElementById('review-modal').classList.remove('hidden');
}

(function initReviewWorkspaces() {
    const close = () => document.getElementById('review-modal').classList.add('hidden');
    document.getElementById('btn-continue-review')?.addEventListener('click', openReviewPicker);
    document.getElementById('review-close')?.addEventListener('click', close);
    document.getElementById('review-ok')?.addEventListener('click', close);
    setInterval(_reviewAutosave, REVIEW_AUTOSAVE_MS);
    _i18nReady.then(_reviewRefreshContinue);
})();
