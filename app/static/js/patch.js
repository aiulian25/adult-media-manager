/* ═══ Update metadata (R08) ═══
   Write chosen fields of the selected matched files without renaming them. The
   server plans first — per file, each field's value now and after, and what a
   remux would write — and Apply sends exactly the request that was previewed, so
   what runs is what was shown. Changing a field or the mode asks for a new
   preview. Container writes then show in the embed queue like any other. */

const PATCH_API = '/api/metadata-patch';
const PATCH_TARGETS = ['nfo', 'tags'];
const PATCH_IN_PLACE = ['mkvpropedit', 'atomicparsley'];

let _patchPreviewed = null;   // the request the shown plan answers

function _patchItems() {
    return [...selectedMatchIndices].sort((a, b) => a - b)
        .map(i => matchedResults[i])
        .filter(result => result && result.match && result.original)
        .map(result => ({ file_path: result.original.path, scene: result.match }));
}

function _patchRequest() {
    const fields = [...document.querySelectorAll('#patch-modal .patch-fields input:checked')].map(box => box.value);
    return { items: _patchItems(), fields, embed_mode: document.getElementById('patch-mode').value };
}

function _patchValue(value) {
    if (Array.isArray(value)) return value.join(', ') || '—';
    return value || '—';
}

function _patchSetSummary(text) {
    document.getElementById('patch-summary').textContent = text;
}

function _patchStale() {
    _patchPreviewed = null;
    document.getElementById('patch-apply').disabled = true;
    if (document.getElementById('patch-diff').childElementCount) _patchSetSummary(t('patch.stale'));
}

function openPatchModal() {
    _patchPreviewed = null;
    document.getElementById('patch-mode').value = _getEmbedMode();
    document.getElementById('patch-diff').replaceChildren();
    document.getElementById('patch-apply').disabled = true;
    _patchSetSummary(_patchItems().length ? '' : t('patch.none_selected'));
    document.getElementById('patch-modal').classList.remove('hidden');
}

function _closePatchModal() {
    document.getElementById('patch-modal').classList.add('hidden');
}

function _patchTargetLine(target, kind) {
    const line = document.createElement('div');
    line.className = 'patch-target';
    const name = document.createElement('b');
    name.textContent = t(kind === 'nfo' ? 'patch.target_nfo' : 'patch.target_tags');
    line.appendChild(name);
    const notes = [];
    if (target.unreadable) notes.push(t('patch.unreadable'));
    if (target.problem) notes.push(t('patch.cannot_tag', { reason: target.problem }));
    if (target.changes.length && target.strategy) {
        notes.push(PATCH_IN_PLACE.includes(target.strategy) ? t('patch.strategy_inplace')
            : `${t('patch.strategy_remux')} · ${formatFileSize(target.bytes_written)}`);
    }
    if (!target.changes.length) notes.push(t('patch.no_change'));
    const detail = document.createElement('span');
    detail.className = 'up-tiny';
    detail.textContent = notes.join(' · ');
    line.appendChild(detail);
    target.changes.forEach(field => {
        const change = document.createElement('div');
        change.className = 'patch-change';
        change.textContent = `${t('merge.field_' + field)}: ${_patchValue(target.before[field])} → ${_patchValue(target.after[field])}`;
        line.appendChild(change);
    });
    return line;
}

function _patchFileRow(file) {
    const row = document.createElement('div');
    const targets = PATCH_TARGETS.filter(kind => file.targets && file.targets[kind]);
    const changes = targets.some(kind => file.targets[kind].changes.length);
    row.className = `patch-file${changes ? '' : ' is-unchanged'}`;
    const name = document.createElement('div');
    name.className = 'patch-name';
    name.textContent = file.path.slice(file.path.lastIndexOf('/') + 1);
    name.title = file.path;
    row.appendChild(name);
    if (file.error) {
        const error = document.createElement('div');
        error.className = 'field-error';
        error.textContent = file.error;
        row.appendChild(error);
        return row;
    }
    if (file.locked && file.locked.length) {
        const locked = document.createElement('div');
        locked.className = 'up-tiny';
        locked.textContent = t('patch.locked', { fields: file.locked.map(f => t('merge.field_' + f)).join(', ') });
        row.appendChild(locked);
    }
    targets.forEach(kind => row.appendChild(_patchTargetLine(file.targets[kind], kind)));
    return row;
}

async function _patchPost(endpoint, body) {
    const response = await fetch(`${PATCH_API}/${endpoint}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
        const detail = Array.isArray(data.detail) ? data.detail.map(d => d.msg).join('; ') : data.detail;
        throw new Error(detail || response.statusText);
    }
    return data;
}

async function previewPatch() {
    const request = _patchRequest();
    if (!request.items.length) { _patchSetSummary(t('patch.none_selected')); return; }
    if (!request.fields.length) { _patchSetSummary(t('patch.pick_field')); return; }
    let plan;
    try {
        plan = await _patchPost('plan', request);
    } catch (error) {
        _patchSetSummary(error.message);
        return;
    }
    document.getElementById('patch-diff').replaceChildren(...plan.files.map(_patchFileRow));
    const cost = plan.bytes_written ? ` ${t('patch.remux_cost', { size: formatFileSize(plan.bytes_written) })}` : '';
    _patchSetSummary(t('patch.summary', { n: plan.changing, total: plan.files.length }) + cost);
    _patchPreviewed = plan.changing ? request : null;
    document.getElementById('patch-apply').disabled = !_patchPreviewed;
}

async function applyPatch() {
    if (!_patchPreviewed) return;
    const request = { ..._patchPreviewed, operation_id: _newOperationId() };
    document.getElementById('patch-apply').disabled = true;
    let outcome;
    try {
        outcome = await _patchPost('apply', request);
    } catch (error) {
        _patchSetSummary(error.message);
        document.getElementById('patch-apply').disabled = false;
        return;
    }
    _patchPreviewed = null;
    _closePatchModal();
    const updated = outcome.results.filter(result => result.changed.length).length;
    const failed = outcome.results.filter(result => result.error);
    showToast(t('patch.title'), t('patch.done', { n: updated }), 'success', 4000);
    if (failed.length) {
        showToast(t('patch.title'), t('patch.failed', { n: failed.length, reason: failed[0].error }), 'error', 8000);
    }
    if (outcome.embed_job_id) _pollEmbedStatus(outcome.embed_job_id, outcome.embedding);
}

(function initPatch() {
    document.getElementById('patch-preview')?.addEventListener('click', previewPatch);
    document.getElementById('patch-apply')?.addEventListener('click', applyPatch);
    document.getElementById('patch-cancel')?.addEventListener('click', _closePatchModal);
    document.getElementById('patch-close')?.addEventListener('click', _closePatchModal);
    document.querySelectorAll('#patch-modal .patch-fields input, #patch-mode')
        .forEach(control => control.addEventListener('change', _patchStale));
})();
