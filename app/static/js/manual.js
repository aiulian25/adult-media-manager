const COMPANION_WARNING_TOAST_MS = 8000;
const MANUAL_SAVE_TIMEOUT_MS = 60 * 1000;
const MANUAL_TOAST_MS = 5000;

// ── One editor, many requests ──────────────────────────────────────────────
// The modal is reused for every file, but a fetch, thumbnail run or save can
// outlive the file it was started for. Each open or close starts a new
// generation; work started under an older one leaves the editor alone. A save
// carries its own file, scene and form, so its answer only ever touches that file.
let _manualEditGeneration = 0;
let _manualDraftScene = null;               // everything known about the scene being edited
const _manualSaveChains = new Map();        // file key -> the save still running for it
const _manualFileKeys = new Map();          // path a save renamed to -> the file's key
const _manualMovedPaths = new Map();        // path -> where a save renamed it
const _manualFailedDrafts = new Map();      // path -> scene from a save that failed
const _manualSaveAttempts = new Map();      // path -> {form, operationId} for retries

// ── Sources and changes (R05) ───────────────────────────────────────────────
// What each provider says about the editable fields, which source each field
// keeps and whether it is locked. Choices are the file's own, saved with it and
// applied by the server to every later match; this drawer only edits them.
const MERGE_FIELDS = ['title', 'release_date', 'site', 'performers', 'tags', 'description'];
const MERGE_PROVIDERS = ['tpdb', 'stashdb'];
const MERGE_TYPED = 'manual';
const MERGE_FOLLOW = '';      // no choice: the field takes whatever the next match says
let _manualSources = {};     // provider -> its scene, for the file being edited
let _manualChoices = null;   // field -> {source, locked}; null until the saved ones are known
let _manualHistory = {};     // field -> [{value, source, at}]
let _manualChoicesFailed = false;

// ═══ Manual date validation ═══
// The release date is optional, but when present it must be a real calendar
// date within a sane range (no typos like year 0205, no future releases). The
// <input type="date"> already enforces YYYY-MM-DD; this adds the range/real-date
// guard and an inline message. Pure client-side UX — the value is non-secret and
// is XML-escaped / path-sanitised downstream, so no server change is required.
const _MANUAL_DATE_MIN = '1900-01-01';

/** @returns {{valid: boolean, error: string}} — empty value is valid (optional field). */
function _validateManualDate(value) {
    const v = (value || '').trim();
    if (!v) return { valid: true, error: '' };

    // Must be an exact ISO calendar date (round-trips through Date without rollover).
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(v);
    if (m) {
        const [y, mo, d] = [+m[1], +m[2], +m[3]];
        const dt = new Date(Date.UTC(y, mo - 1, d));
        const real = dt.getUTCFullYear() === y && dt.getUTCMonth() === mo - 1 && dt.getUTCDate() === d;
        if (real) {
            const todayIso = new Date().toISOString().slice(0, 10);
            if (v < _MANUAL_DATE_MIN || v > todayIso) {
                return { valid: false, error: t('manual.date_range', { min: _MANUAL_DATE_MIN, max: todayIso }) };
            }
            return { valid: true, error: '' };
        }
    }
    return { valid: false, error: t('manual.date_invalid') };
}

/** Show/clear the inline date error; returns whether the date is valid. */
function _refreshManualDateError() {
    const input = document.getElementById('manual-date');
    const errEl = document.getElementById('manual-date-error');
    const { valid, error } = _validateManualDate(input ? input.value : '');
    if (errEl) {
        errEl.textContent = valid ? '' : error;
        errEl.classList.toggle('is-shown', !valid);
    }
    if (input) input.classList.toggle('input-error', !valid);
    return valid;
}

// ═══ Manual Edit Modal ═══

// Provider identity of the last fetched scene (F7). Set by _fetchSceneFromUrl,
// reset on every modal open, forwarded by saveManualMetadata so the NFO gets a
// real <uniqueid type="stashdb|tpdb"> and the confirmed cache entry keeps the
// provider linkage. Stays null for hand-typed entries → id remains "manual".
let manualSceneId = null;
let manualSceneSource = null;
// Cover art + provider page from a Fetch — sent with Save so the manual path
// gets the same NFO art/poster the batch rename path has (F3/F7 parity).
let manualPosterUrl = null;
let manualFanartUrl = null;
let manualSceneUrl = null;
function closeManualEditor() {
    _manualEditGeneration++;
    manualEditModal.classList.add('hidden');
}

/**
 * Open the editor for one file. `scene` is the match the user chose, so editing
 * starts from everything that match knows rather than from the bare scan record.
 */
function openManualEditModal(fileData, scene = null) {
    _manualEditGeneration++;
    currentManualFile = { ...fileData };
    const failedDraft = _manualFailedDrafts.get(fileData.path);
    const startingScene = failedDraft || scene;
    _manualDraftScene = startingScene ? JSON.parse(JSON.stringify(startingScene)) : null;
    const draft = _manualDraftScene || {};
    generatedThumbnails = [];
    selectedThumbnailIndex = null;
    // Provider identity and art never leak between files (F7); they come from
    // this file's own scene or a Fetch made for it.
    manualSceneId = draft.id && draft.id !== 'manual' ? draft.id : null;
    manualSceneSource = draft.source || null;
    manualPosterUrl = draft.poster_url || null;
    manualFanartUrl = draft.fanart_url || null;
    manualSceneUrl = draft.url || null;
    _manualSources = MERGE_PROVIDERS.includes(draft.source) && !draft.manual_entry ? { [draft.source]: draft } : {};
    _manualChoices = null;
    _manualHistory = {};
    _manualChoicesFailed = false;
    _loadManualChoices(fileData.oshash, _manualEditGeneration);

    // Populate form
    document.getElementById('manual-edit-filename').textContent = fileData.filename;
    document.getElementById('manual-title').value =
        draft.title || fileData.scene_title || fileData.clean_name || '';
    document.getElementById('manual-site').value = draft.site || fileData.site || '';
    const manualDate = document.getElementById('manual-date');
    manualDate.value = draft.release_date || fileData.release_date || '';
    manualDate.max = new Date().toISOString().slice(0, 10);   // no future releases
    _refreshManualDateError();                                // validate any pre-filled value
    document.getElementById('manual-quality').value = draft.quality || fileData.quality || '';
    const descEl = document.getElementById('manual-description');
    if (descEl) descEl.value = draft.description || '';

    manualPerformers = [...(draft.performers || fileData.performers || [])];
    manualTags = [...(draft.tags || [])];
    renderChips('performers', manualPerformers);
    renderChips('tags', manualTags);
    document.getElementById('manual-performer-input').value = '';
    document.getElementById('manual-tag-input').value = '';

    // Reset the StashDB / ThePornDB URL fields, buttons and status for this file:
    // a fetch still running for the previous file must not leave them busy.
    [['manual-stashdb-url', 'manual-stashdb-fetch', 'manual.stashdb_fetch'],
     ['manual-tpdb-url', 'manual-tpdb-fetch', 'manual.tpdb_fetch']].forEach(([inputId, btnId, labelKey]) => {
        const input = document.getElementById(inputId);
        if (input) input.value = '';
        const btn = document.getElementById(btnId);
        if (btn) { btn.disabled = false; btn.textContent = t(labelKey); }
    });
    _setSceneFetchStatus('manual-stashdb-status', '', null);
    _setSceneFetchStatus('manual-tpdb-status', '', null);

    // Show thumbnails section
    document.getElementById('manual-thumbnails-section').style.display = 'block';
    document.getElementById('manual-thumbnails-grid').innerHTML = '';

    manualEditModal.classList.remove('hidden');
    if (failedDraft) showToast(t('manual.draft_restored_title'), t('manual.draft_restored'), 'info', MANUAL_TOAST_MS);
}

/**
 * The scene as the form now describes it: every field the draft carried, with the
 * ones the form edits replaced. Performer genders follow their performer.
 */
function _manualFormScene() {
    const draft = _manualDraftScene || {};
    const scene = {
        ...draft,
        title: document.getElementById('manual-title').value.trim(),
        site: document.getElementById('manual-site').value.trim() || null,
        performers: [...manualPerformers],
        release_date: document.getElementById('manual-date').value || null,
        tags: [...manualTags],
        quality: document.getElementById('manual-quality').value || null,
        description: document.getElementById('manual-description')?.value.trim() || null,
        id: manualSceneId,
        source: manualSceneSource,
        poster_url: manualPosterUrl,
        fanart_url: manualFanartUrl,
        url: manualSceneUrl,
    };
    if (Array.isArray(draft.performer_genders)) {
        const genders = new Map((draft.performers || []).map(
            (name, index) => [name, draft.performer_genders[index] ?? null]));
        scene.performer_genders = manualPerformers.map(name => genders.get(name) ?? null);
    }
    return scene;
}

// ─── Fetch metadata from a pasted scene URL (StashDB or ThePornDB) ───
// Shows an inline status (no native alerts). Populates title/site/date and
// REPLACES the performer/tag chips with the fetched scene's values so the form
// reflects exactly what was fetched (the user can still tweak before saving).
// One shared implementation drives both sources; the per-source endpoint, DOM
// ids and i18n keys are passed in.
function _setSceneFetchStatus(statusId, msg, kind /* 'ok' | 'error' | null */) {
    const el = document.getElementById(statusId);
    if (!el) return;
    el.textContent = msg || '';
    el.classList.toggle('is-error', kind === 'error');
    el.classList.toggle('is-ok', kind === 'ok');
}

async function _fetchSceneFromUrl(cfg) {
    const input = document.getElementById(cfg.inputId);
    const btn = document.getElementById(cfg.btnId);
    const url = (input ? input.value : '').trim();
    if (!url) {
        _setSceneFetchStatus(cfg.statusId, t(cfg.needUrlKey), 'error');
        if (input) input.focus();
        return;
    }

    const origLabel = btn ? btn.textContent : '';
    if (btn) { btn.disabled = true; btn.textContent = t(cfg.fetchingKey); }
    _setSceneFetchStatus(cfg.statusId, t(cfg.fetchingKey), null);
    const generation = _manualEditGeneration;
    const isCurrent = () => generation === _manualEditGeneration;

    try {
        const res = await fetch(cfg.endpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url }),
        });
        if (!res.ok) {
            let detail = t(cfg.failedKey);
            try {
                const j = await res.json();
                // Typed lookup failure (roadmap-2 F15): {code: auth|rate_limit|
                // rejected|network} maps through the same keys the match rows use,
                // so "API key rejected" reads identically on both surfaces.
                if (j.detail && typeof j.detail === 'object' && j.detail.code) {
                    detail = lookupErrorMessage(j.detail.code);
                } else if (j.detail) {
                    detail = j.detail;
                }
            } catch (_) {}
            throw new Error(detail);
        }
        const data = await res.json();
        // Fetched for a file whose editor has since closed or moved on.
        if (!isCurrent()) return;
        const scene = data.scene || {};
        _manualDraftScene = { ...scene };
        if (MERGE_PROVIDERS.includes(scene.source)) _manualSources[scene.source] = scene;

        // Populate scalar fields. A field locked in "Sources and changes" keeps its value.
        if (scene.title && !_manualLocked('title')) document.getElementById('manual-title').value = scene.title;
        if (scene.site && !_manualLocked('site')) document.getElementById('manual-site').value = scene.site;
        const dateInput = document.getElementById('manual-date');
        if (dateInput && !_manualLocked('release_date')) { dateInput.value = scene.release_date || ''; _refreshManualDateError(); }
        // Synopsis + provider identity (F7) — the endpoint already returns
        // them; keep them so Save writes <plot> and a real <uniqueid>.
        const descEl = document.getElementById('manual-description');
        if (descEl && !_manualLocked('description')) descEl.value = scene.description || '';
        manualSceneId = scene.id || null;
        manualSceneSource = scene.source || null;
        manualPosterUrl = scene.poster_url || null;
        manualFanartUrl = scene.fanart_url || null;
        manualSceneUrl = scene.url || null;

        // Replace performer + tag chips with the fetched values
        if (!_manualLocked('performers')) manualPerformers = Array.isArray(scene.performers) ? [...scene.performers] : [];
        if (!_manualLocked('tags')) manualTags = Array.isArray(scene.tags) ? [...scene.tags] : [];
        renderChips('performers', manualPerformers);
        renderChips('tags', manualTags);
        _renderManualSources();

        _setSceneFetchStatus(cfg.statusId, t(cfg.loadedKey, { title: scene.title || '' }), 'ok');
    } catch (err) {
        if (isCurrent()) _setSceneFetchStatus(cfg.statusId, err.message || t(cfg.failedKey), 'error');
    } finally {
        if (btn && isCurrent()) { btn.disabled = false; btn.textContent = origLabel || t(cfg.fetchKey); }
    }
}

// ─── Sources and changes (R05) ───

function _manualLocked(field) {
    return !!(_manualChoices && _manualChoices[field] && _manualChoices[field].locked);
}

async function _loadManualChoices(oshash, generation) {
    if (!oshash) { _manualChoices = {}; _renderManualSources(); return; }
    try {
        const res = await fetch(`/api/field-choices/${encodeURIComponent(oshash)}`);
        if (!res.ok) throw new Error(res.statusText);
        const record = await res.json();
        if (generation !== _manualEditGeneration) return;
        // The server's snapshots are each provider's own values; a merged match is not.
        Object.entries(record.snapshots || {}).forEach(([source, snap]) => {
            if (MERGE_PROVIDERS.includes(source)) _manualSources[source] = snap;
        });
        _manualChoices = Object.fromEntries(Object.entries(record.choices || {})
            .map(([field, choice]) => [field, { source: choice.source, locked: !!choice.locked }]));
        _manualHistory = record.history || {};
        // The form shows what the choices give, however the editor was opened:
        // a locked field its kept value, a followed one its source's latest.
        Object.entries(record.choices || {}).forEach(([field, choice]) => {
            const follows = !choice.locked && _manualSources[choice.source];
            _manualSetField(field, follows ? _manualSources[choice.source][field] : choice.value);
        });
    } catch (_) {
        if (generation !== _manualEditGeneration) return;
        _manualChoicesFailed = true;
    }
    _renderManualSources();
}

/** What the form holds for `field` now. */
function _manualFieldValue(field) {
    if (field === 'performers') return [...manualPerformers];
    if (field === 'tags') return [...manualTags];
    const ids = { title: 'manual-title', release_date: 'manual-date', site: 'manual-site', description: 'manual-description' };
    return document.getElementById(ids[field]).value.trim() || null;
}

function _manualSetField(field, value) {
    if (field === 'performers') { manualPerformers = [...(value || [])]; renderChips('performers', manualPerformers); return; }
    if (field === 'tags') { manualTags = [...(value || [])]; renderChips('tags', manualTags); return; }
    const ids = { title: 'manual-title', release_date: 'manual-date', site: 'manual-site', description: 'manual-description' };
    document.getElementById(ids[field]).value = value || '';
    if (field === 'release_date') _refreshManualDateError();
}

function _mergeText(value) {
    return Array.isArray(value) ? (value.join(', ') || '—') : (value || '—');
}

/** Equal as values: a missing field and an empty one agree. */
function _mergeSame(first, second) {
    const normal = value => (Array.isArray(value) ? (value.length ? value : null) : (value || null));
    return JSON.stringify(normal(first)) === JSON.stringify(normal(second));
}

/** The source a field's current form value would be pinned to: a provider that says exactly this, else typed. */
function _manualPinSource(field) {
    const current = _manualFieldValue(field);
    return Object.keys(_manualSources).find(source => _mergeSame(_manualSources[source][field], current)) || MERGE_TYPED;
}

function _manualChoose(field, source, locked) {
    if (!_manualChoices) return;
    if (source === MERGE_FOLLOW) {
        delete _manualChoices[field];
    } else {
        if (MERGE_PROVIDERS.includes(source)) _manualSetField(field, _manualSources[source][field]);
        _manualChoices[field] = { source, locked };
    }
    _renderManualSources();
}

function _manualSourceRow(field) {
    const row = document.createElement('div');
    const offered = Object.keys(_manualSources);
    const values = [...offered.map(source => _manualSources[source][field]), _manualFieldValue(field)];
    row.className = `merge-row${values.every(value => _mergeSame(value, values[0])) ? '' : ' differs'}`;
    const label = document.createElement('b');
    label.textContent = t('merge.field_' + field);
    row.appendChild(label);
    const chosen = (_manualChoices[field] || {}).source || MERGE_FOLLOW;
    const locked = _manualLocked(field);
    for (const source of [MERGE_FOLLOW, ...offered, MERGE_TYPED]) {
        const option = document.createElement('label');
        option.className = 'merge-option';
        const radio = document.createElement('input');
        radio.type = 'radio';
        radio.name = `merge-${field}`;
        radio.value = source;
        radio.checked = source === chosen;
        radio.addEventListener('change', () => _manualChoose(field, source, _manualLocked(field)));
        const text = document.createElement('span');
        if (source === MERGE_FOLLOW) {
            text.textContent = t('merge.follow');
        } else {
            const value = source === MERGE_TYPED ? _manualFieldValue(field) : _manualSources[source][field];
            text.textContent = `${t('merge.source_' + source)}: ${_mergeText(value)}`;
        }
        option.append(radio, text);
        row.appendChild(option);
    }
    const lock = document.createElement('label');
    lock.className = 'merge-lock';
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.checked = locked;
    // Locking a field nobody chose pins the value it has now.
    box.addEventListener('change', () => _manualChoose(field, chosen === MERGE_FOLLOW ? _manualPinSource(field) : chosen, box.checked));
    const lockText = document.createElement('span');
    lockText.textContent = t('merge.lock');
    lock.append(box, lockText);
    row.appendChild(lock);
    const last = (_manualHistory[field] || []).at(-1);
    if (last) {
        const note = document.createElement('small');
        note.className = 'merge-history';
        note.textContent = t('merge.last_change', { time: new Date(last.at * 1000).toLocaleString(),
            value: _mergeText(last.value), source: t('merge.source_' + last.source) });
        row.appendChild(note);
    }
    return row;
}

function _renderManualSources() {
    const body = document.getElementById('manual-sources-body');
    if (!body) return;
    const message = _manualChoicesFailed ? t('merge.load_failed') : (_manualChoices === null ? t('merge.loading') : '');
    if (message) {
        const note = document.createElement('p');
        note.className = 'set-hint';
        note.textContent = message;
        body.replaceChildren(note);
        return;
    }
    const rows = MERGE_FIELDS.map(_manualSourceRow);
    if (!Object.keys(_manualSources).length) {
        const hint = document.createElement('p');
        hint.className = 'set-hint';
        hint.textContent = t('merge.no_sources');
        rows.unshift(hint);
    }
    body.replaceChildren(...rows);
}

function fetchStashDBScene() {
    return _fetchSceneFromUrl({
        endpoint: '/api/stashdb/scene',
        inputId: 'manual-stashdb-url', btnId: 'manual-stashdb-fetch', statusId: 'manual-stashdb-status',
        needUrlKey: 'manual.stashdb_need_url', fetchingKey: 'manual.stashdb_fetching',
        failedKey: 'manual.stashdb_failed', loadedKey: 'manual.stashdb_loaded', fetchKey: 'manual.stashdb_fetch',
    });
}

function fetchTPDBScene() {
    return _fetchSceneFromUrl({
        endpoint: '/api/tpdb/scene',
        inputId: 'manual-tpdb-url', btnId: 'manual-tpdb-fetch', statusId: 'manual-tpdb-status',
        needUrlKey: 'manual.tpdb_need_url', fetchingKey: 'manual.tpdb_fetching',
        failedKey: 'manual.tpdb_failed', loadedKey: 'manual.tpdb_loaded', fetchKey: 'manual.tpdb_fetch',
    });
}

function addManualPerformer() {
    const input = document.getElementById('manual-performer-input');
    const name = input.value.trim();
    
    if (name && !manualPerformers.includes(name)) {
        manualPerformers.push(name);
        addChipToList('performers', name);
        input.value = '';
    }
}

function addManualTag() {
    const input = document.getElementById('manual-tag-input');
    const tag = input.value.trim();
    
    if (tag && !manualTags.includes(tag)) {
        manualTags.push(tag);
        addChipToList('tags', tag);
        input.value = '';
        // Persist new user-created tags to the server
        fetch('/api/tags', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({tag})
        }).then(() => { allTags = []; }); // reset cache so next load gets fresh list
    }
    document.getElementById('tag-suggestions').style.display = 'none';
}

// ─── Tag autocomplete ───
let allTags = [];

async function loadTags() {
    if (allTags.length) return;
    try {
        const res = await fetch('/api/tags');
        const data = await res.json();
        allTags = data.tags || [];
    } catch (_) {}
}

function filterTagSuggestions(query) {
    const ul = document.getElementById('tag-suggestions');
    const input = document.getElementById('manual-tag-input');
    const q = query.trim().toLowerCase();
    
    loadTags().then(() => {
        const matches = allTags.filter(t =>
            !manualTags.includes(t) &&
            (q === '' || t.toLowerCase().includes(q))
        ).slice(0, 20);

        const items = matches.map(tag => _suggestionItem([tag], () => pickTag(tag)));

        // If the typed text isn't in the list, offer to create it
        const exact = q && !allTags.some(t => t.toLowerCase() === q) && !manualTags.some(t => t.toLowerCase() === q);
        if (exact) {
            const newTag = query.trim();
            items.push(_suggestionItem([t('manual.tag_create', { tag: newTag })], () => pickTag(newTag),
                                       'tag-create-new'));
        }

        if (!items.length) { ul.style.display = 'none'; return; }

        ul.replaceChildren(...items);
        _positionDropdown(ul, input);
        ul.style.display = 'block';
    });
}

function pickTag(tag) {
    if (!manualTags.includes(tag)) {
        manualTags.push(tag);
        addChipToList('tags', tag);
    }
    document.getElementById('manual-tag-input').value = '';
    document.getElementById('tag-suggestions').style.display = 'none';
    // If it's a new tag not in the curated list, save it
    if (!allTags.includes(tag)) {
        fetch('/api/tags', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({tag})
        }).then(() => { allTags = []; });
    }
}

/** One suggestion row. Site, network and tag names come from providers and users, so
 *  they go in as text, never as markup (A13). */
function _suggestionItem(label, onPick, className = '') {
    const item = document.createElement('li');
    if (className) item.className = className;
    item.append(...label);
    item.addEventListener('click', onPick);
    return item;
}

// ─── Site autocomplete ───
function _positionDropdown(ul, inputEl) {
    const rect = inputEl.getBoundingClientRect();
    ul.style.position = 'fixed';
    ul.style.top = (rect.bottom + 2) + 'px';
    ul.style.left = rect.left + 'px';
    ul.style.width = rect.width + 'px';
    ul.style.zIndex = '9999';
    ul.style.margin = '0';
}

async function searchSiteSuggestions(query) {
    const ul = document.getElementById('site-suggestions');
    const input = document.getElementById('manual-site');
    const q = query.trim();
    // Allow empty query — returns locally cached known sites
    if (q.length > 0 && q.length < 2) { ul.style.display = 'none'; return; }
    
    try {
        const url = q ? `/api/search-sites?q=${encodeURIComponent(q)}` : '/api/search-sites';
        const res = await fetch(url);
        if (!res.ok) { ul.style.display = 'none'; return; }
        const data = await res.json();
        const sites = data.sites || [];
        
        if (!sites.length) { ul.style.display = 'none'; return; }
        
        ul.replaceChildren(...sites.map(site => {
            const network = (typeof site.network === 'string') ? site.network : (site.network && site.network.name) || '';
            const label = [site.name];
            if (network) {
                const networkLabel = document.createElement('span');
                networkLabel.className = 'site-suggestion-network';
                networkLabel.textContent = `(${network})`;
                label.push(' ', networkLabel);
            }
            return _suggestionItem(label, () => pickSite(site.name, network));
        }));
        _positionDropdown(ul, input);
        ul.style.display = 'block';
    } catch (_) {
        ul.style.display = 'none';
    }
}

function pickSite(name, network) {
    document.getElementById('manual-site').value = name;
    document.getElementById('site-suggestions').style.display = 'none';
    // Save to known sites cache
    fetch('/api/known-sites', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name, network: network || ''})
    }).catch(() => {});
}

function addChipToList(type, text) {
    const listId = type === 'performers' ? 'manual-performers-list' : 'manual-tags-list';
    const list = document.getElementById(listId);

    // Build chip with DOM APIs — never inject performer/tag text via innerHTML
    // to prevent XSS from TPDB-supplied or user-entered values.
    const chip = document.createElement('span');
    chip.className = 'chip';
    chip.appendChild(document.createTextNode(text));

    // Performers are ORDERED (the first is {performer} and leads names/NFO) —
    // ◀ ▶ arrows let the user swap positions, mirroring the match-card UI.
    if (type === 'performers') {
        [[-1, '◀'], [1, '▶']].forEach(([d, sym]) => {
            const b = document.createElement('span');
            b.className = 'chip-arrow';
            b.textContent = sym;
            b.title = t(d < 0 ? 'match.move_left' : 'match.move_right', { name: text });
            b.addEventListener('click', () => _moveManualPerformer(text, d));
            chip.appendChild(b);
        });
    }

    const removeBtn = document.createElement('span');
    removeBtn.className = 'chip-remove';
    removeBtn.textContent = '×';
    // Use a closure so text never appears in an HTML/JS attribute context.
    removeBtn.addEventListener('click', () => removeChip(type, text));
    chip.appendChild(removeBtn);

    list.appendChild(chip);
}

// Move a performer to an arbitrary position; the ◀ ▶ arrows and the drag both
// route through here (for adjacent positions a move IS the old swap), matching
// _movePerformerTo on the match cards.
function _moveManualPerformerTo(from, to) {
    const n = manualPerformers.length;
    if (from === to || from < 0 || to < 0 || from >= n || to >= n) return;
    manualPerformers = arrayMove(manualPerformers, from, to);
    renderChips('performers', manualPerformers);
}

function _moveManualPerformer(name, d) {
    const i = manualPerformers.indexOf(name);
    _moveManualPerformerTo(i, i + d);
}

function removeChip(type, text) {
    if (type === 'performers') {
        manualPerformers = manualPerformers.filter(p => p !== text);
        renderChips('performers', manualPerformers);
    } else {
        manualTags = manualTags.filter(t => t !== text);
        renderChips('tags', manualTags);
    }
}

function renderChips(type, items) {
    const listId = type === 'performers' ? 'manual-performers-list' : 'manual-tags-list';
    const list = document.getElementById(listId);
    list.innerHTML = '';
    items.forEach(item => addChipToList(type, item));
    // Only PERFORMERS are ordered (the first leads the name and the NFO), so
    // only that list is draggable — tags are a set. Binding is idempotent and
    // delegated, so re-rendering the chips above never needs a rebind.
    if (type === 'performers') {
        enableChipReorder(list, '.chip', '.chip-arrow, .chip-remove',
                          _moveManualPerformerTo);
    }
}

async function generateThumbnails() {
    if (!currentManualFile) return;
    const generation = _manualEditGeneration;
    const isCurrent = () => generation === _manualEditGeneration;

    const grid = document.getElementById('manual-thumbnails-grid');
    grid.innerHTML = `<div class="thumbnail-loading">${escapeHtml(t('thumbnail.generating'))}</div>`;
    
    try {
        const response = await fetch('/api/extract-thumbnails', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({file_path: currentManualFile.path})
        });
        
        if (!response.ok) throw new Error(t('thumbnail.extract_failed'));
        
        const data = await response.json();
        if (!isCurrent()) return;
        generatedThumbnails = data.thumbnails;
        
        // Render thumbnails
        grid.innerHTML = data.thumbnails.map((thumb, idx) => `
            <div class="thumbnail-option">
                <img src="${escapeHtml(thumb.data)}" alt="${escapeHtml(t('thumbnail.alt', { n: idx + 1 }))}">
                <div class="timestamp">${escapeHtml(formatTimestamp(thumb.timestamp))}</div>
            </div>
        `).join('');
        grid.querySelectorAll('.thumbnail-option').forEach((option, index) =>
            option.addEventListener('click', () => selectThumbnail(index)));

    } catch (error) {
        if (!isCurrent()) return;
        grid.innerHTML = `<div style="color: var(--error); text-align: center;">${escapeHtml(t('thumbnail.error', { message: error.message }))}</div>`;
    }
}

function selectThumbnail(index) {
    selectedThumbnailIndex = index;
    
    // Update UI
    document.querySelectorAll('.thumbnail-option').forEach((el, idx) => {
        el.classList.toggle('selected', idx === index);
    });
}

function formatTimestamp(seconds) {
    const mins = Math.floor(seconds / 60);
    const secs = Math.floor(seconds % 60);
    return `${mins}:${secs.toString().padStart(2, '0')}`;
}

async function saveManualMetadata() {
    if (!currentManualFile) return;
    
    const title = document.getElementById('manual-title').value.trim();
    if (!title) {
        showToast('Title required', 'Please enter a scene title.', 'error');
        document.getElementById('manual-title').focus();
        return;
    }

    // Block save on an invalid release date (range / non-real date).
    if (!_refreshManualDateError()) {
        const dateInput = document.getElementById('manual-date');
        showToast(t('manual.date_invalid_title'), _validateManualDate(dateInput.value).error, 'error');
        dateInput.focus();
        return;
    }

    const file = currentManualFile;
    const scene = _manualFormScene();
    const metadata = {
        file_path: file.path,
        title: scene.title,
        site: scene.site,
        performers: scene.performers,
        release_date: scene.release_date,
        tags: scene.tags,
        quality: scene.quality,
        thumbnail_index: selectedThumbnailIndex,
        embed_mode: _getEmbedMode(),
        // F7: synopsis + provider identity (null for hand-typed entries —
        // the backend then keeps id="manual" and writes no <uniqueid>).
        description: scene.description,
        scene_id: scene.id,
        source: scene.source,
        // Art + provider page from the scene or a Fetch (null for hand-typed entries).
        poster_url: scene.poster_url,
        fanart_url: scene.fanart_url,
        url: scene.url,
        // R05: the file's per-field choices (null when they could not be loaded,
        // which leaves the saved ones untouched) and what each provider said.
        field_choices: _manualChoices,
        sources: Object.fromEntries(Object.entries(_manualSources).filter(([s]) => MERGE_PROVIDERS.includes(s))),
        // Honor the active naming template/preset on save (checkbox, default on).
        rename: document.getElementById('manual-rename-template')?.checked === true,
        template: template.value,
        flat: flatRename.checked,
        on_conflict: _conflictPolicy(),
        performer_limit: _performerLimit(),
    };

    // Close modal immediately — the save continues in the background, bound to this file.
    closeManualEditor();

    // One save per file at a time: a second one waits for the first, then follows
    // any rename it made.
    const key = _manualFileKeys.get(file.path) || file.path;
    const previous = _manualSaveChains.get(key) || Promise.resolve();
    const run = previous.then(() => _sendManualSave(file, scene, metadata, key));
    _manualSaveChains.set(key, run);
    await run;
    if (_manualSaveChains.get(key) === run) _manualSaveChains.delete(key);
}

/** Where a file is now, after any renames earlier saves made. */
function _manualCurrentPath(path) {
    let current = path;
    while (_manualMovedPaths.has(current)) current = _manualMovedPaths.get(current);
    return current;
}

async function _sendManualSave(file, scene, metadata, key) {
    const displayName = file.name || file.path.split('/').pop();
    const path = _manualCurrentPath(file.path);
    const body = { ...metadata, file_path: path };
    showBgJob(displayName);

    // The request now only writes the NFO sidecar + selects a thumbnail and
    // returns immediately; the heavy FFmpeg container remux runs in the
    // background (tracked via /api/embed-status). A short timeout is enough to
    // catch a hung connection without the old multi-minute wait.
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), MANUAL_SAVE_TIMEOUT_MS);

    try {
        // A timeout may have lost only the response, so saving the same form again
        // keeps its id and the server returns the first outcome.
        const form = JSON.stringify(body);
        let attempt = _manualSaveAttempts.get(file.path);
        if (!attempt || attempt.form !== form) {
            attempt = { form, operationId: _newOperationId() };
            _manualSaveAttempts.set(file.path, attempt);
        }
        const response = await fetch('/api/save-manual-metadata', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ ...body, operation_id: attempt.operationId }),
            signal: controller.signal
        });
        _manualSaveAttempts.delete(file.path);

        clearTimeout(timeoutId);

        if (!response.ok) {
            let detail = t('manual.save_failed_reason');
            try { const j = await response.json(); detail = j.detail || detail; } catch (_) {}
            throw new Error(detail);
        }

        const data = await response.json();
        _manualFailedDrafts.delete(file.path);

        // Template rename happened server-side — track the file under its NEW
        // path (matchedResults, catalog states, any later rename all key on it).
        const savedPath = data.new_path || path;
        if (savedPath !== path) {
            _manualMovedPaths.set(path, savedPath);
            _manualFileKeys.set(savedPath, key);
        }
        const savedName = savedPath.split('/').pop();
        const savedFile = savedPath === file.path ? file
            : { ...file, path: savedPath, filename: savedName, name: savedName };
        if (data.rename_note) {
            showToast(t('manual.rename_skipped'), data.rename_note, 'info', MANUAL_TOAST_MS);
        }
        if (data.poster_note) {
            showToast(t('manual.poster_skipped'), data.poster_note, 'info', MANUAL_TOAST_MS);
        }

        // The match keeps everything the scene carried; the server's accepted
        // values replace only the fields it was sent.
        const match = {
            ...scene,
            ...data.metadata,
            thumbnail_url: data.thumbnail_url || scene.thumbnail_url || null,
            manual_entry: true,
        };
        if (Array.isArray(scene.performer_genders)) match.performer_genders = scene.performer_genders;

        // Update this file's row, found by any path it has had.
        const paths = new Set([file.path, path, savedPath]);
        const existingIndex = matchedResults.findIndex(r => paths.has(r.original.path));
        if (existingIndex >= 0) {
            matchedResults[existingIndex] = {
                ...matchedResults[existingIndex], original: savedFile, match, confidence: 100 };
        } else {
            matchedResults.push({ original: savedFile, match, confidence: 100 });
        }
        
        // Refresh display
        displayMatches();

        hideBgJob();
        const failedCompanions = (data.companions || []).filter(c => !c.success);
        if (failedCompanions.length) {
            showToast(t('manual.saved_title'), t('rename.companions_failed', {
                n: failedCompanions.length,
                name: failedCompanions[0].old_path.split('/').pop(),
                reason: failedCompanions[0].error || '',
            }), 'error', COMPANION_WARNING_TOAST_MS);
        }

        // NFO sidecar is written → metadata is durable immediately. If a
        // container embed was requested it now runs in the background; reuse the
        // shared embed-status poller (banner + progress) instead of blocking.
        if (data.embed_job_id) {
            showToast(t('manual.saved_title'), t('manual.saved_embedding'), 'success', 3000);
            _pollEmbedStatus(data.embed_job_id, 1);
        } else {
            showToast(t('manual.saved_title'), displayName, 'success', 3000);
        }

    } catch (error) {
        clearTimeout(timeoutId);
        hideBgJob();
        // Nothing typed is lost: Edit on this file brings the draft back.
        _manualFailedDrafts.set(file.path, scene);
        const title = t('manual.save_failed_title', { name: displayName });
        const kept = t('manual.draft_kept');
        if (error.name === 'AbortError') {
            showToast(title, `${t('error.save_timeout')} ${kept}`, 'error', MANUAL_TOAST_MS);
            showStatus(t('error.save_timeout'), 'error');
        } else if (!navigator.onLine || error.message === 'Failed to fetch' || error.message.includes('NetworkError')) {
            showToast(title, `${t('error.save_network')} ${kept}`, 'error', MANUAL_TOAST_MS);
            showStatus(t('error.save_network'), 'error');
        } else {
            showToast(title, `${error.message} ${kept}`, 'error', MANUAL_TOAST_MS);
            showStatus(t('error.save_generic', { message: error.message }), 'error');
        }
    }
}


// The drawer shows the form's current values, which may have changed while it was closed.
document.getElementById('manual-sources')?.addEventListener('toggle', _renderManualSources);
