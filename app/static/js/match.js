// ═══ Match Files (streaming + cancellable) ═══
//
// Matching streams results over SSE so the UI fills in incrementally AND the user
// can CANCEL a long match at any time: the Match button becomes a Cancel button
// while matching runs — a second function on the same button (onMatchClick). Cancel
// closes the EventSource; the server detects the disconnect between files, cancels
// the still-pending lookups, and flushes whatever it already matched to the cache
// (see match_stream's is_disconnected check), so partial results are kept, never
// lost. Identical across Docker/deb/AppImage — pure SSE + FastAPI, no platform code.
let _matchEventSource = null;   // active SSE handle, or null when idle
let _matchInProgress  = false;  // true between start and done/error/cancel
let _matchStopped     = false;  // true when the user pressed Cancel
let _matchResolve     = null;   // resolves the matchFiles() promise on cancel
// Results become cards while the run goes on (F27). They join matchedResults in
// arrival order at each redraw, so a card keeps its place and index while the
// reader works on it; the run's input order is restored once, when it ends.
const MATCH_ORDER = Symbol('matchOrder');   // position in the run's input
let _matchArrivals = [];                    // received, not yet shown
let _matchListExpanded = false;             // "Show all" clicked during this run
let _matchTotal = 0;                        // files this run was asked to match
const PROVIDER_STATUS_POLL_MS = 2000;
let _providerStatusTimer = null;
const _matchLiveRender = _throttledRender(_renderLiveMatches);

// Dispatch the Match button click: start a match, or cancel the running one. The
// single button carries both functions (start ⇄ cancel); wired in core.js.
function onMatchClick() {
    if (_matchInProgress) cancelMatch();
    else                  matchFiles();
}

// Swap the Match button between its "Match" and "Cancel" faces. It stays clickable
// in both states; the data-i18n attr is swapped too so a mid-match language change
// still localises the label correctly.
function _setMatchRunning(running) {
    _matchInProgress = running;
    clearInterval(_providerStatusTimer);
    _providerStatusTimer = running ? setInterval(refreshProviderStatus, PROVIDER_STATUS_POLL_MS) : null;
    if (!running) refreshProviderStatus();
    if (!btnMatch) return;
    if (running) {
        btnMatch.dataset.i18n = 'nav.cancel_match';
        btnMatch.textContent  = t('nav.cancel_match');
        btnMatch.classList.add('btn-cancel');
        btnMatch.disabled = false;   // must stay clickable so the user can cancel
    } else {
        btnMatch.dataset.i18n = 'nav.match';
        btnMatch.textContent  = t('nav.match');
        btnMatch.classList.remove('btn-cancel');
    }
}

// Cancel an in-flight match, keeping the results matched so far. Closing the
// EventSource disconnects the request (this does NOT fire an SSE error event); the
// server stops between files and flushes the cache, and we publish the partials.
function cancelMatch() {
    if (!_matchEventSource) return;
    _matchStopped = true;
    try { _matchEventSource.close(); } catch (_) { /* ignore */ }
    _matchEventSource = null;
    _finishMatch(true);
    if (_matchResolve) { _matchResolve(); _matchResolve = null; }
}

/** Move received results into matchedResults; only the settled ones start selected. */
function _takeMatchArrivals() {
    const arrived = _matchArrivals;
    _matchArrivals = [];
    arrived.forEach(result => {
        if (_startsSelected(result)) selectedMatchIndices.add(matchedResults.length);
        matchedResults.push(result);
    });
    return arrived.length;
}

/** A redraw while matching runs: new cards appear, and the reader's selection,
 *  edits, open alternatives and focus stay as they were. Postponed while focus
 *  is on a control it could not find again. */
function _renderLiveMatches() {
    const focus = _resultsFocusKey();
    if (focus === undefined) { _matchLiveRender.request(); return; }
    const alreadyListed = matchedResults.length;
    if (!_takeMatchArrivals()) return;
    if (_canAppendMatchCards(alreadyListed)) {
        _appendMatchCards(alreadyListed);
        _restoreResultsFocus(focus);
        return;
    }
    const openAlternatives = [...resultsContainer.querySelectorAll('[data-alts]:not([hidden])')]
        .map(panel => panel.closest('[id^="match-item-"]')?.id).filter(Boolean);
    displayMatches(false);
    openAlternatives.forEach(id => {
        const panel = document.getElementById(id)?.querySelector('[data-alts]');
        if (!panel) return;
        if (!panel.childElementCount) _fillAlternatives(panel, parseInt(id.slice('match-item-'.length), 10));
        panel.hidden = false;
    });
    _restoreResultsFocus(focus);
}

/** End of a run: everything received is in, listed in the run's input order,
 *  and the selection follows its results to their new places. */
function _settleMatches() {
    _matchLiveRender.cancel();
    _takeMatchArrivals();
    const chosen = new Set([...selectedMatchIndices].map(i => matchedResults[i]));
    const order = result => result[MATCH_ORDER] ?? Number.MAX_SAFE_INTEGER;
    matchedResults = [...matchedResults].sort((a, b) => order(a) - order(b));
    selectedMatchIndices = new Set(
        matchedResults.map((result, i) => (chosen.has(result) ? i : null)).filter(i => i !== null));
}

// Publish what was received before a Cancel and restore the button. The normal
// "done" path finalises inline (it has the server's matched/total counts); this
// handles only the cancelled case so partial work isn't discarded.
function _finishMatch(stopped) {
    _settleMatches();
    _setMatchRunning(false);
    if (stopped) {
        const matched = matchedResults.filter(m => m.match).length;
        progressFill.style.width = '0%';
        showStatus(t('status.match_stopped', { matched, total: _matchTotal }), 'info');
        displayMatches(false);
        btnRename.disabled = matched === 0;
        setTimeout(() => {
            statusBar.classList.add('hidden');
            progressFill.style.width = '0%';
        }, 2500);
    }
}

// Client-side chunk size (F11). Mirrors the server's _SSE_MAX_FILES DoS cap
// (main.py) — keep the two in sync. `let` (not const) so tests can shrink it.
let MATCH_CHUNK_SIZE = 500;

async function matchFiles() {
    // Only match files the user has checked (default: all)
    const filesToMatch = selectedScannedIndices.size > 0
        ? [...selectedScannedIndices].sort((a,b) => a-b).map(i => scannedFiles[i])
        : scannedFiles;

    if (filesToMatch.length === 0) return;

    const total = filesToMatch.length;
    showStatus(t('status.matching_start', { total }));
    progressFill.style.width = '0%';
    btnRename.disabled = true;
    _matchStopped = false;
    _matchTotal = total;

    // A new run starts an empty list that fills as results arrive.
    matchedResults = [];
    selectedMatchIndices = new Set();
    matchFilter = 'all';
    _matchArrivals = [];
    _matchListExpanded = false;

    const datasource = document.getElementById('datasource').value;
    // "Re-match" forces a fresh API query, ignoring the persistent cache (D3).
    const refresh = !!document.getElementById('ignore-cache')?.checked;

    // Sequential sessions of ≤500 files (F11): the server caps each session as
    // a DoS guard, so the client paces itself instead of silently losing file
    // 501+. Cancel stops the current stream AND the remaining chunks.
    const chunks = Math.ceil(total / MATCH_CHUNK_SIZE);
    _setMatchRunning(true);
    let matchedTotal = 0;
    let failed = false;

    for (let c = 0; c < chunks && !_matchStopped && !failed; c++) {
        const base = c * MATCH_CHUNK_SIZE;
        const chunkFiles = filesToMatch.slice(base, base + MATCH_CHUNK_SIZE);
        const out = await _streamOneMatchSession(chunkFiles, base, {
            datasource, refresh, total, chunks, chunk: c + 1,
        });
        if (out.error) failed = true;
        else matchedTotal += out.matched;
    }

    if (_matchStopped) return;      // cancelMatch → _finishMatch published partials
    _settleMatches();
    if (failed) {
        // Keep what completed instead of discarding finished chunks.
        displayMatches(false);
        _setMatchRunning(false);
        btnRename.disabled = matchedResults.filter(m => m.match).length === 0;
        return;
    }
    progressFill.style.width = '100%';
    showStatus(t('status.matched', { matched: matchedTotal, total }), 'success');
    displayMatches(false);
    _setMatchRunning(false);
    btnRename.disabled = matchedResults.filter(m => m.match).length === 0;
    setTimeout(() => {
        statusBar.classList.add('hidden');
        progressFill.style.width = '0%';
    }, 2000);
}

// Run ONE match session (≤500 files) and stream its results in as they arrive,
// each tagged with its place in the run (`baseIndex` + its index in the session). Resolves {matched} on done, {matched: 0} on cancel,
// {error: true} on failure (error already shown). Factored out of matchFiles
// so the chunk loop (F11) reuses the exact session + SSE flow.
function _streamOneMatchSession(files, baseIndex, ctx) {
    return new Promise(async (resolve) => {
        // Stage 1: POST the file list to register a server-side session.
        // This avoids URL query-string size limits that would break large batches.
        let sessionId;
        try {
            const sessResp = await fetch('/api/match-session', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ files, datasource: ctx.datasource,
                                       auto_match: true, refresh: ctx.refresh }),
            });
            if (!sessResp.ok) {
                const err = await sessResp.json().catch(() => ({}));
                showStatus(t('error.match_failed', { message: err.detail || sessResp.statusText }), 'error');
                resolve({ matched: 0, error: true });
                return;
            }
            sessionId = (await sessResp.json()).session_id;
        } catch (err) {
            showStatus(t('error.match_failed', { message: err.message }), 'error');
            resolve({ matched: 0, error: true });
            return;
        }

        // Stage 2: open the SSE stream using only the opaque session token.
        _matchResolve = () => resolve({ matched: 0 });   // cancelMatch path
        const es = new EventSource(`/api/match-stream?session_id=${encodeURIComponent(sessionId)}`);
        _matchEventSource = es;

        es.addEventListener('progress', (e) => {
            const d = JSON.parse(e.data);
            const done = baseIndex + d.done;
            const pct = Math.round((done / ctx.total) * 100);
            progressFill.style.width = `${pct}%`;
            if (ctx.chunks > 1) {
                showStatus(t('status.matching_chunk',
                    { done, total: ctx.total, chunk: ctx.chunk, chunks: ctx.chunks }));
            } else {
                // Show truncated filename so long paths don't overflow the bar
                const short = d.filename.length > 60
                    ? '…' + d.filename.slice(-57)
                    : d.filename;
                showStatus(t('status.matching_file', { done, total: ctx.total, filename: short }));
            }
        });

        // A file needs its fingerprint computed — the slow part of a StashDB match.
        es.addEventListener('stage', (e) => {
            const d = JSON.parse(e.data);
            const short = d.filename.length > 60 ? '…' + d.filename.slice(-57) : d.filename;
            showStatus(t('status.matching_fingerprint', { filename: short }));
        });

        es.addEventListener('result', (e) => {
            const d = JSON.parse(e.data);
            if (ctx.onResult) { ctx.onResult(d.index, d.match); return; }
            d.match[MATCH_ORDER] = baseIndex + d.index;
            _matchArrivals.push(d.match);
            _matchLiveRender.request();
        });

        es.addEventListener('done', (e) => {
            es.close();
            _matchEventSource = null;
            _matchResolve = null;
            const d = JSON.parse(e.data);
            resolve({ matched: d.matched });
        });

        es.addEventListener('error', (e) => {
            es.close();
            _matchEventSource = null;
            _matchResolve = null;
            // A user Cancel closes the stream via cancelMatch() (which already
            // finalised); browsers may still fire a generic error on close, so
            // swallow it here instead of flashing a spurious "connection error".
            if (_matchStopped) { resolve({ matched: 0 }); return; }
            // Otherwise it's a real failure; the server may also emit a structured
            // error event with a detail payload.
            let msg = 'Match failed — connection error';
            if (e.data) {
                try { msg = JSON.parse(e.data).detail || msg; } catch { /* ignore */ }
            }
            showStatus(t('error.match_failed', { message: msg }), 'error');
            progressFill.style.width = '0%';
            resolve({ matched: 0, error: true });
        });
    });
}

// ═══ Retrying failed lookups (R18) ═══
// A lookup that failed (key, rate limit, network) is not a miss. Retrying asks
// the provider again for those files only: every other row, its selection and
// its edits stay as they are, and nothing is rescanned.

function _lookupFailures() {
    return matchedResults.map((result, i) => (result.lookup_error ? i : null)).filter(i => i !== null);
}

async function retryFailedLookups(indices = _lookupFailures()) {
    if (_matchInProgress || !indices.length) return;
    const datasource = document.getElementById('datasource').value;
    const total = indices.length;
    const chunks = Math.ceil(total / MATCH_CHUNK_SIZE);
    _matchStopped = false;
    _matchTotal = total;
    showStatus(t('match.retrying', { n: total }));
    progressFill.style.width = '0%';
    _setMatchRunning(true);
    let fixed = 0;
    for (let chunk = 0; chunk < chunks && !_matchStopped; chunk++) {
        const targets = indices.slice(chunk * MATCH_CHUNK_SIZE, (chunk + 1) * MATCH_CHUNK_SIZE);
        const out = await _streamOneMatchSession(targets.map(i => matchedResults[i].original), chunk * MATCH_CHUNK_SIZE, {
            datasource, refresh: false, total, chunks, chunk: chunk + 1,
            onResult: (position, result) => {
                const target = targets[position];
                result[MATCH_ORDER] = matchedResults[target][MATCH_ORDER];
                matchedResults[target] = result;
                if (!result.match) return;
                if (_startsSelected(result)) selectedMatchIndices.add(target);
                fixed++;
            },
        });
        if (out.error) break;
    }
    if (_matchStopped) return;      // cancelMatch → _finishMatch published what arrived
    _setMatchRunning(false);
    displayMatches(false);
    showStatus(t('match.retried', { fixed, total, left: _lookupFailures().length }), fixed ? 'success' : 'info');
    btnRename.disabled = matchedResults.filter(m => m.match).length === 0;
}

/** Beside the source picker: shown only while the provider is pausing or refusing the key. */
async function refreshProviderStatus() {
    const pill = document.getElementById('provider-status');
    if (!pill) return;
    let status;
    try {
        const response = await fetch('/api/provider-status');
        if (!response.ok) return;
        status = await response.json();
    } catch (_) {
        return;   // the status is a hint; the rows still say what failed
    }
    const state = status[document.getElementById('datasource').value] || {};
    const shown = state.state === 'waiting' || state.state === 'key_rejected';
    pill.hidden = !shown;
    pill.className = `provider-status is-${state.state}`;
    pill.textContent = shown ? t(`provider.${state.state}`, { seconds: state.wait_seconds }) : '';
}

document.getElementById('datasource')?.addEventListener('change', refreshProviderStatus);

// ═══ Write NFO ═══

/** The row's NFO button is an icon; its state is named for screen readers and the tooltip. */
function _setNfoButton(btn, icon, label) {
    btn.textContent = icon;
    btn.title = label;
    btn.setAttribute('aria-label', label);
}
async function writeNfo(index) {
    const result = matchedResults[index];
    if (!result || !result.match) return;

    const btn = document.getElementById(`nfo-btn-${index}`);
    if (btn) { btn.disabled = true; _setNfoButton(btn, '⏳', t('match.nfo_writing')); }

    try {
        const resp = await fetch('/api/write-nfo', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                file_path: result.original.path,
                scene_data: result.match,
                // Scan-entry fields (duration/quality/codec) → NFO runtime +
                // streamdetails (F5), matching what a rename's Phase-2 writes.
                file_data: result.original,
            }),
        });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.detail || resp.statusText);
        if (btn) { _setNfoButton(btn, '✅', t('match.nfo_written')); btn.style.color = 'var(--success)'; }
    } catch (err) {
        if (btn) { btn.disabled = false; _setNfoButton(btn, '📄', t('match.write_nfo')); }
        showStatus(t('match.nfo_write_failed', { reason: err.message }), 'error');
    }
}

async function writeSelectedNfos() {
    const toWrite = [...selectedMatchIndices].sort((a, b) => a - b)
        .map(i => ({ r: matchedResults[i], i }))
        .filter(({ r }) => r && r.match);

    if (toWrite.length === 0) return;

    const allBtn = document.getElementById('write-all-nfo-btn');
    if (allBtn) { allBtn.disabled = true; allBtn.textContent = `⏳ ${t('match.nfo_writing')}`; }

    showStatus(t('match.nfo_bulk_progress', { n: toWrite.length }));
    progressFill.style.width = '0%';

    let attempted = 0;
    let written = 0;
    let firstError = '';
    for (const { r, i } of toWrite) {
        const btn = document.getElementById(`nfo-btn-${i}`);
        try {
            const resp = await fetch('/api/write-nfo', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ file_path: r.original.path, scene_data: r.match, file_data: r.original }),
            });
            const data = await resp.json();
            if (!resp.ok) throw new Error(data.detail || resp.statusText);
            written++;
            if (btn) { _setNfoButton(btn, '✅', t('match.nfo_written')); btn.style.color = 'var(--success)'; btn.disabled = true; }
        } catch (err) {
            firstError = firstError || err.message;
            // The row stays clickable: it is the retry for this one file.
            if (btn) { btn.disabled = false; _setNfoButton(btn, '📄', t('match.write_nfo')); btn.title = err.message; }
        }
        attempted++;
        progressFill.style.width = `${Math.round((attempted / toWrite.length) * 100)}%`;
    }

    const failed = attempted - written;
    if (allBtn) {
        allBtn.disabled = false;
        allBtn.textContent = failed ? t('match.nfo_bulk_retry') : `✅ ${t('match.nfo_all_written')}`;
        allBtn.style.color = failed ? '' : 'var(--success)';
    }
    if (failed) {
        showStatus(t('match.nfo_bulk_failed', { written, failed, reason: firstError }), 'error');
        return;
    }
    showStatus(t('match.nfo_bulk_done', { written, total: toWrite.length }), 'success');
    setTimeout(() => { statusBar.classList.add('hidden'); progressFill.style.width = '0%'; }, 3000);
}

const CONFIDENCE_HIGH_MIN = 80;
const CONFIDENCE_MEDIUM_MIN = 50;
// Categories whose evidence is enough for a card to be labelled High.
const HIGH_BAND_CATEGORIES = ['high', 'confirmed'];

/**
 * Classify a 0–100 confidence into a band for human-readable interpretation.
 * Returns { key, label, cls } where cls drives the colour (CSS) and label is
 * localised. Bands: High ≥ 80, Medium 50–79, Low < 50.
 */
function _confidenceBand(pct) {
    if (pct >= CONFIDENCE_HIGH_MIN) return { key: 'high',   label: t('match.band_high'),   cls: 'conf-high' };
    if (pct >= CONFIDENCE_MEDIUM_MIN) return { key: 'medium', label: t('match.band_medium'), cls: 'conf-medium' };
    return { key: 'low', label: t('match.band_low'), cls: 'conf-low' };
}

/**
 * The band a match card shows (A09). A high score on little evidence, or one the
 * review filter still sends for a look, is shown as Medium, so the label agrees
 * with the filters and with Select high-confidence. The percentage is unchanged.
 */
function _cardBand(result) {
    const enoughEvidence = HIGH_BAND_CATEGORIES.includes(_matchCategory(result));
    const shown = enoughEvidence ? result.confidence : Math.min(result.confidence, CONFIDENCE_HIGH_MIN - 1);
    return _confidenceBand(shown);
}

/**
 * Provenance badge for a match: user-confirmed > cached (D3) > fingerprint (U4).
 * Returns an HTML string (possibly empty).
 */
function _matchBadge(result) {
    // Compact rail: icon-only pills; the label + hint live in the tooltip
    // (and aria-label) so nothing is lost for screen readers.
    const mk = (cls, icon, label, hint) =>
        `<span class="${escapeHtml(cls)}" role="img" aria-label="${escapeHtml(label)}" title="${escapeHtml(label)} — ${escapeHtml(hint)}">${escapeHtml(icon)}</span>`;
    if (result.user_confirmed) {
        return mk('conf-verified', '★', t('match.confirmed'), t('match.confirmed_hint'));
    }
    if (result.previous_decision) {
        return mk('conf-cached', '⇄', t('match.new_proposal'),
                  t('match.new_proposal_hint', { title: result.previous_decision.title || '' }));
    }
    if (result.confirmation_unverified) {
        return mk('conf-cached', '☆', t('match.confirm_unverified'), t('match.confirm_unverified_hint'));
    }
    if (_isRecordedScene(result)) {
        return mk('conf-verified', '#', t('match.recorded_id'), t('match.recorded_id_hint'));
    }
    if (result.second_source && result.second_source.found) {
        const source = _sourceName(result.second_source.asked);
        return mk('conf-cached', '⇆', t('match.second_source', { source }), t('match.second_source_hint', { source }));
    }
    if (result.cached || result.match_method === 'cache') {
        return mk('conf-cached', '⚡', t('match.cached'), t('match.cached_hint'));
    }
    if (result.match_method === 'fingerprint') return _fingerprintBadge(result, mk);
    return '';
}

/**
 * R05: a card whose fields come from more than one source says which, and
 * where a locked or chosen value differs from what this match offered.
 */
function _mergeBadge(result) {
    const sources = result.field_sources || {};
    const fields = Object.keys(sources);
    if (!fields.length) return '';
    const parts = fields.map(field => {
        const chosen = sources[field];
        const lock = chosen.locked ? `, ${t('merge.locked')}` : '';
        const differs = chosen.offered != null && JSON.stringify(chosen.offered) !== JSON.stringify(chosen.value)
            ? ` — ${t('merge.offered', { value: Array.isArray(chosen.offered) ? chosen.offered.join(', ') : chosen.offered })}`
            : '';
        return `${t('merge.field_' + field)}: ${t('merge.source_' + chosen.source)}${lock}${differs}`;
    });
    const label = t('merge.badge');
    return `<span class="conf-cached" role="img" aria-label="${escapeHtml(label)}" title="${
        escapeHtml(`${label} — ${parts.join(' · ')}`)}">⧉</span>`;
}

/** R05: an alternative still keeps the fields locked for this file. Fields that
 *  follow a source are applied again by the server at the next match. */
function _withLockedFields(scene, sources) {
    const kept = { ...scene };
    Object.entries(sources || {}).forEach(([field, chosen]) => { if (chosen.locked) kept[field] = chosen.value; });
    return kept;
}

const FINGERPRINT_OSHASH = 'OSHASH';
const FINGERPRINT_PHASH = 'PHASH';

/** Whether the hit rests on the perceptual hash alone. Judged by the hash the
 *  scene really holds when the provider listed them; otherwise by what was sent,
 *  which may only have included the perceptual one. */
function _isPerceptualHit(evidence) {
    const matched = evidence.matched || [];
    if (matched.length) return !matched.includes(FINGERPRINT_OSHASH);
    return (evidence.queried || []).includes(FINGERPRINT_PHASH);
}

/**
 * A fingerprint badge that says only what the evidence supports (F15): which
 * hash matched, whether more than one scene answered, and whether the file's
 * details disagree. Nothing here claims the file is byte-identical.
 */
function _fingerprintBadge(result, mk) {
    const evidence = result.fingerprint || {};
    if (evidence.candidates > 1) {
        return mk('conf-cached', '⚠', t('match.fingerprint_ambiguous'),
                  t('match.fingerprint_ambiguous_hint', { n: evidence.candidates }));
    }
    if ((evidence.conflicts || []).length) {
        const fields = evidence.conflicts.map(c => t(`match.conflict_${c}`)).join(', ');
        return mk('conf-cached', '⚠', t('match.fingerprint_conflict'),
                  t('match.fingerprint_conflict_hint', { fields }));
    }
    if (_isPerceptualHit(evidence)) {
        return mk('conf-verified', '≈', t('match.fingerprint_perceptual'), t('match.fingerprint_perceptual_hint'));
    }
    return mk('conf-verified', '✓', t('match.fingerprint'), t('match.fingerprint_hint'));
}

const RETRIEVED_BY_SCENE_ID = 'scene_id';
const PROVIDERS = ['tpdb', 'stashdb'];

/** A provider's name as the page writes it. */
function _sourceName(source) {
    return t(`merge.source_${source}`);
}

/** What an unmatched row says: nothing found, and where it was looked for when
 *  the second source was asked too. */
function _noMatchText(result) {
    const asked = result.second_source && result.second_source.asked;
    if (!asked) return t('match.no_match');
    const first = PROVIDERS.find(source => source !== asked);
    return t('match.no_match_either', { first: _sourceName(first), second: _sourceName(asked) });
}

/** Looked up by the scene id the file's NFO or the catalog holds, not searched for. */
function _isRecordedScene(result) {
    return Boolean(result.ranking) && result.ranking.retrieved_by === RETRIEVED_BY_SCENE_ID;
}

/** Several scenes or contradicting details: a person decides, not the bulk selector. */
function _fingerprintNeedsReview(result) {
    const evidence = result.fingerprint;
    return Boolean(evidence && (evidence.candidates > 1 || (evidence.conflicts || []).length));
}

/** The evidence leaves this suggestion open, however high its score. */
function _needsDecision(result) {
    return _fingerprintNeedsReview(result) || (result.review_reasons || []).length > 0;
}

/** Open, and nobody has ticked, accepted or confirmed it: renamed if asked, never learned from. */
function _isUndecided(result) {
    return _needsDecision(result) && !result.approved && !result.user_confirmed;
}

/** The strongest reason a card is sent for review, said beside its score. */
function _reviewReasonNote(result) {
    if (result.user_confirmed) return '';
    const evidence = result.fingerprint || {};
    const reasons = [
        evidence.candidates > 1 && t('match.fingerprint_ambiguous'),
        (evidence.conflicts || []).length > 0 && t('match.fingerprint_conflict'),
        ...(result.review_reasons || []).map(reason => t(`match.review_${reason}`)),
    ].filter(Boolean);
    if (!reasons.length) return '';
    return `<span class="conf-evidence conf-review-reason" title="${escapeHtml(t('match.review_hint'))}">⚠ ${
        escapeHtml(reasons[0])}</span>`;
}

/**
 * Evidence-coverage note (D7): "based on title + duration only" so a high % on a
 * sparse match reads as honest agreement among the *available* fields rather than
 * an unqualified score. Returns an HTML string (empty when no field info).
 */
function _evidenceNote(result) {
    const fields = result.match_fields;
    if (!Array.isArray(fields) || fields.length === 0) return '';
    const names = fields.map(f => t('match.field_' + f));
    return `<span class="conf-evidence" title="${escapeHtml(t('match.based_on_hint'))}">${
        escapeHtml(t('match.based_on', { fields: names.join(', ') }))
    }</span>`;
}

// Cap the up-front match rows like the scanned list (R3/U1). Matches are already
// server-capped at 500 (_SSE_MAX_FILES), so this mainly avoids a large DOM build;
// selection is tracked in selectedMatchIndices (a Set), never the DOM, so capping
// never changes which files get renamed.
const MATCH_RENDER_CAP = 300;

/**
 * Build one match row by cloning the #tpl-match-row / #tpl-match-nomatch template
 * (review item R3) instead of concatenating a giant HTML string. User-supplied
 * text is set via textContent (XSS-safe by construction); the badge/evidence
 * helpers return already-escaped HTML and go into dedicated slots; handlers are
 * wired with addEventListener (no inline on* / JSON string-escaping).
 * @param {{result: object, index: number}} item
 * @returns {Node}
 */
function _buildMatchRow({ result, index }) {
    const orig = result.original || {};

    if (!result.match) {
        const node = document.getElementById('tpl-match-nomatch')
            .content.firstElementChild.cloneNode(true);
        node.id = `match-item-${index}`;
        node.querySelector('.match-cb').dataset.index = index;
        // F15: a failed provider call is NOT "no match" — say the lookup
        // errored so the user knows the result is unknown rather than absent.
        if (result.review_stale) {
            // R03: the file changed after this review was saved; its old match was dropped.
            node.querySelector('[data-nomatch]').textContent = `⚠ ${t('review.stale_row')}`;
        } else if (result.lookup_error) {
            node.querySelector('[data-nomatch]').textContent = `⚠ ${lookupErrorMessage(result.lookup_error)}`;
        } else {
            node.querySelector('[data-nomatch]').textContent = `❌ ${_noMatchText(result)}`;
        }
        // Show the file size even with no match so duplicates can be compared and
        // the user can decide which copy to keep.
        const nmSize = formatFileSize(orig.size);
        node.querySelector('[data-original]').textContent =
            `${orig.filename || ''}${nmSize ? ' · ' + nmSize : ''}`;
        const editBtn = node.querySelector('[data-edit]');
        editBtn.textContent = `✏️ ${t('match.edit_manually')}`;
        editBtn.addEventListener('click', () => openManualEditModal(orig));
        if (result.lookup_error) {
            const retryBtn = document.createElement('button');
            retryBtn.type = 'button';
            retryBtn.className = editBtn.className;
            retryBtn.dataset.retry = '';
            retryBtn.textContent = `↻ ${t('match.retry_one')}`;
            retryBtn.addEventListener('click', () => retryFailedLookups([index]));
            editBtn.before(retryBtn);
        }
        _wireRemoveButton(node, orig);
        _wireAlternatives(node, result, index, 'match.suggestions');
        return node;
    }

    const m = result.match;
    const node = document.getElementById('tpl-match-row')
        .content.firstElementChild.cloneNode(true);
    node.id = `match-item-${index}`;
    node.dataset.index = index;

    const cb = node.querySelector('.match-cb');
    cb.dataset.index = index;
    // Derive checked from the selection Set (not hardcoded) so rows revealed
    // later via "Show all" reflect any prior Select-All / deselect (mirrors scan).
    cb.checked = selectedMatchIndices.has(index);
    cb.addEventListener('change', () => toggleMatchFile(index, cb.checked));

    // Thumbnail (optional)
    if (m.thumbnail_url) {
        const wrap = node.querySelector('[data-thumb]');
        const img = wrap.querySelector('img');
        img.src = m.thumbnail_url;
        img.alt = m.title || '';
        wrap.hidden = false;
    }

    // Title + optional (Manual) / (Your pick) tag
    node.querySelector('[data-title]').textContent = m.title || '';
    if (m.manual_entry) {
        const tag = node.querySelector('[data-manual]');
        tag.textContent = ` ${t('match.manual_badge')}`;
        tag.hidden = false;
    } else if (result.match_method === 'user_pick') {
        // Alternative chosen by the user (F3) — mark it like a manual entry.
        const tag = node.querySelector('[data-manual]');
        tag.textContent = ` ${t('match.picked_badge')}`;
        tag.hidden = false;
    }

    // Output chip: paint the cached preview immediately (the batch fetch
    // refreshes it); hidden until a name is known.
    if (result._preview_name) {
        const outEl = node.querySelector('[data-output-name]');
        outEl.textContent = result._preview_name;
        outEl.title = result._preview_name;
        node.querySelector('[data-output]').hidden = false;
    }

    // Meta: site / performers / date
    node.querySelector('[data-site]').textContent = m.site || '';
    if (m.performers && m.performers.length) {
        const el = node.querySelector('[data-performers]');
        _renderPerformerStrip(el, node.querySelector('[data-order-note]'), result, index);
        el.hidden = false;
    }
    // Order-note line (skip pill + order pills) — for EVERY matched card,
    // performer count no longer gates it.
    _renderOrderNote(node.querySelector('[data-order-note]'), result, index);
    if (m.release_date) {
        const el = node.querySelector('[data-date]');
        el.textContent = m.release_date;
        el.hidden = false;
    }

    // Tags (first 5)
    if (m.tags && m.tags.length) {
        const tagsEl = node.querySelector('[data-tags]');
        m.tags.slice(0, 5).forEach(tagText => {
            const span = document.createElement('span');
            span.className = 'tag';
            span.textContent = tagText;
            tagsEl.appendChild(span);
        });
        tagsEl.hidden = false;
    }

    // Original filename + derived file tech (resolution/source/group from the
    // detector, D4) surfaced as a tie-breaker hint.
    // Include the file size in the tech line so duplicates are easy to compare.
    const tech = [orig.quality, orig.source, orig.group, formatFileSize(orig.size)]
        .filter(Boolean).join(' · ');
    node.querySelector('[data-original]').textContent =
        `${t('match.original_label')}: ${orig.filename || ''}${tech ? ' · ' + tech : ''}`;

    // Confidence: badge slot + band + bar + evidence note
    const band = _cardBand(result);
    const later = result.postponed
        ? `<span class="conf-later">${escapeHtml(t('commands.later_badge'))}</span>` : '';
    const badgeHtml = _matchBadge(result) + _mergeBadge(result) + later;
    if (badgeHtml) {
        const slot = node.querySelector('[data-badge]');
        slot.innerHTML = badgeHtml;   // helper output is pre-escaped
        slot.hidden = false;
    }
    const bandEl = node.querySelector('[data-band]');
    bandEl.classList.add(band.cls);
    bandEl.textContent = `${band.label} · ${result.confidence}%`;
    const bar = node.querySelector('[data-bar]');
    bar.classList.add(band.cls);
    bar.style.setProperty('--confidence', `${result.confidence}%`);
    const evidenceHtml = _evidenceNote(result) + _reviewReasonNote(result);
    if (evidenceHtml) {
        const slot = node.querySelector('[data-evidence]');
        slot.innerHTML = evidenceHtml;   // helper output is pre-escaped
        slot.hidden = false;
    }

    // Actions: edit + write-NFO (keep #nfo-btn-${index} id — writeNfo/writeSelectedNfos use it)
    const editBtn = node.querySelector('[data-edit]');
    editBtn.textContent = '✏️';
    editBtn.title = t('match.edit_btn');
    editBtn.setAttribute('aria-label', t('match.edit_btn'));
    editBtn.addEventListener('click', () => openManualEditModal(orig, result.match));
    const nfoBtn = node.querySelector('[data-nfo]');
    nfoBtn.id = `nfo-btn-${index}`;
    nfoBtn.textContent = '📄';
    nfoBtn.title = t('match.write_nfo');
    nfoBtn.setAttribute('aria-label', t('match.write_nfo'));
    nfoBtn.addEventListener('click', () => writeNfo(index));
    _wireRemoveButton(node, orig, true);

    _wireAlternatives(node, result, index, 'match.alternatives');
    return node;
}

// Alternatives (F3): the server returns the next-best candidates per file —
// surface them behind a toggle so a wrong best-match is one click to fix
// instead of a full Manual Edit round trip. An unmatched file offers the
// closest scenes the same way.
function _wireAlternatives(node, result, index, labelKey) {
    const alts = result.alternatives;
    if (!Array.isArray(alts) || !alts.length) return;
    const altsToggle = node.querySelector('[data-alts-toggle]');
    const altsPanel = node.querySelector('[data-alts]');
    altsToggle.textContent = `▾ ${t(labelKey, { n: alts.length })}`;
    altsToggle.hidden = false;
    altsToggle.addEventListener('click', () => {
        if (altsPanel.hidden && !altsPanel.childElementCount) {
            _fillAlternatives(altsPanel, index);   // lazy build on first open
        }
        altsPanel.hidden = !altsPanel.hidden;
    });
}

// Build the numbered alternative sub-rows for match `index` (F3). textContent
// only — same XSS discipline as the main row builder. Each row: number badge,
// two-line info (title / performers · site · date), "Use #N" button. The
// numbers stay meaningful across swaps because useAlternative() puts the
// replaced match back into the SAME slot.
function _fillAlternatives(panel, index) {
    const r = matchedResults[index];
    if (!r || !Array.isArray(r.alternatives)) return;
    r.alternatives.forEach((alt, altIdx) => {
        const row = document.createElement('div');
        row.className = 'match-alt-row';
        const num = document.createElement('span');
        num.className = 'match-alt-num';
        num.textContent = String(altIdx + 1);
        const info = document.createElement('span');
        info.className = 'match-alt-info';
        const title = document.createElement('span');
        title.className = 'match-alt-title';
        title.textContent = alt.title || '—';
        info.appendChild(title);
        // Performers cap at 3 so one gang scene can't turn the row into a wall.
        const perfs = Array.isArray(alt.performers) ? alt.performers : [];
        const perfText = perfs.slice(0, 3).join(', ')
            + (perfs.length > 3 ? ` +${perfs.length - 3}` : '');
        const meta = document.createElement('span');
        meta.className = 'match-alt-meta';
        if (perfText) {
            const perfEl = document.createElement('b');
            perfEl.textContent = perfText;
            meta.appendChild(perfEl);
        }
        // A scene from another source than the row's match says so: with a second
        // source asked, the two can offer different scenes for one file.
        const shown = r.match && r.match.source;
        const elsewhere = alt.source && PROVIDERS.includes(alt.source) && alt.source !== shown;
        const rest = [alt.site, alt.release_date, elsewhere ? _sourceName(alt.source) : '']
            .filter(Boolean).join(' · ');
        if (rest) meta.appendChild(document.createTextNode((perfText ? ' · ' : '') + rest));
        if (meta.childNodes.length) info.appendChild(meta);
        const useBtn = document.createElement('button');
        useBtn.className = 'glass-btn match-alt-use';
        useBtn.textContent = t('match.use_n', { n: altIdx + 1 });
        useBtn.addEventListener('click', () => useAlternative(index, altIdx));
        row.appendChild(num);
        row.appendChild(info);
        row.appendChild(useBtn);
        panel.appendChild(row);
    });
}

// Swap an alternative in as the row's match (F3). The previous best stays
// pickable (swap, not discard); the row becomes user-confirmed at 100% — a
// pick is ground truth, not a cascade score — and the choice is persisted
// fire-and-forget so a later re-scan/match returns it as a confirmed cache hit.
function useAlternative(index, altIdx) {
    const r = matchedResults[index];
    if (!r || !Array.isArray(r.alternatives) || !r.alternatives[altIdx]) return;
    const alt = r.alternatives[altIdx];
    // A reorder belongs to the candidate it was made on, and is not kept when
    // switching away: the one being left returns to the list as suggested.
    const prev = r.match ? _candidateAsSuggested(r) : null;
    _resetCandidateState(r);
    r.alternatives = r.alternatives.slice();
    // An unmatched file had nothing to put back: its pick just leaves the list.
    r.alternatives.splice(altIdx, 1, ...(prev ? [prev] : []));
    const chosen = _withLockedFields(alt, r.field_sources);
    r.field_sources = Object.fromEntries(Object.entries(r.field_sources || {}).filter(([, s]) => s.locked));
    r.match = chosen;
    r.match_method = 'user_pick';
    r.cached = false;
    r.confidence = 100;
    r.coverage = null;
    r.match_fields = [];
    // The reasons were about the candidate being left; this one a person chose.
    r.review_reasons = [];
    r.approved = true;
    selectedMatchIndices.add(index);
    delete r.previous_decision;
    delete r.confirmation_unverified;
    // Confirmed only once the server has recorded it; until then it is a pick.
    r.user_confirmed = false;
    _redrawCard(index);
    _confirmOnServer(r, alt, chosen);
}

// Record `scene` as the file's confirmed match. The row shows it confirmed only
// once the server has recorded it, and only if it still shows `shown` by then.
function _confirmOnServer(r, scene, shown, onConfirmed = () => _redrawCard(matchedResults.indexOf(r))) {
    if (!r.original || !r.original.oshash) return;
    fetch('/api/confirm-match', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ oshash: r.original.oshash, scene }),
    }).then((res) => {
        if (!res.ok) throw new Error(res.statusText);
        if (r.match !== shown) return;   // the user picked again meanwhile
        r.user_confirmed = true;
        onConfirmed();
    }).catch(() => {
        showToast(t('match.confirm_failed_title'), t('match.confirm_failed', { title: scene.title || '' }), 'error', 5000);
    });
}

// ── Output-name preview (label chip, option B) ────────────────────────────────
// Every matched card shows the FINAL name the active template/preset would
// produce — visible BEFORE the user chooses to rename, for any preset or
// hand-typed template. One debounced batch request to /api/preview-names
// (server-side formatter — single source of truth, no client reimplementation);
// results are cached on the row (r._preview_name) so re-renders paint
// instantly and the fetch only fills what changed.
let _npTimer = null;
let _namePreviewGeneration = 0;   // only the newest request may paint the cards (F18)
// The endpoint answers this many rows per request; more are sent in turns.
const NAME_PREVIEW_BATCH = 500;

function _refreshNamePreviews() {
    clearTimeout(_npTimer);
    _npTimer = setTimeout(_fetchNamePreviews, 300);
}

/** Everything a row's output name depends on: the naming options and its scene.
 *  A row whose key is unchanged already shows the right name. */
function _namePreviewKey(result, options) {
    return `${options}\n${result.original.path}\n${JSON.stringify(result.match)}`;
}

/** The rows whose name is not known for the current options, the drawn cards
 *  first: they are what the reader is looking at. */
function _rowsWithoutName(options) {
    const waiting = matchedResults
        .filter(result => result && result.match && result.original && result.original.path)
        .map(result => ({ result, key: _namePreviewKey(result, options) }))
        .filter(({ result, key }) => result._preview_key !== key);
    const boxes = [...resultsContainer.querySelectorAll('.match-cb[data-index]')];
    // The cards being looked at go first: every drawn card, or, with more drawn
    // than one request names ("Show all" on a long list), those on or near the screen.
    const looked = boxes.length > NAME_PREVIEW_BATCH ? boxes.filter(_isNearTheScreen) : boxes;
    const first = new Set(looked.map(box => matchedResults[parseInt(box.dataset.index, 10)]));
    return [...waiting.filter(row => first.has(row.result)), ...waiting.filter(row => !first.has(row.result))];
}

/** Whether a card is on the screen or within a screen's height of it. */
function _isNearTheScreen(box) {
    const card = box.closest('.match-item').getBoundingClientRect();
    return card.bottom > -window.innerHeight && card.top < 2 * window.innerHeight;
}

async function _namePreviewBatch(rows, naming) {
    const resp = await fetch('/api/preview-names', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            operations: rows.map(({ result }) => ({
                old_path: result.original.path,
                scene_data: result.match,
                file_data: previewFileData(result.original),
            })),
            ...naming,
        }),
    });
    return resp.ok ? resp.json() : null;
}

async function _fetchNamePreviews() {
    const generation = ++_namePreviewGeneration;
    const naming = { template: template.value, flat: flatRename.checked, performer_limit: _performerLimit() };
    const options = JSON.stringify(naming);
    const rows = _rowsWithoutName(options);
    try {
        let start = 0;
        while (start < rows.length) {
            const batch = rows.slice(start, start + NAME_PREVIEW_BATCH);
            const answer = await _namePreviewBatch(batch, naming);
            // A newer request (another template, limit or row set) has been sent since.
            if (generation !== _namePreviewGeneration || !answer) return;
            // The server names as many rows as it will, which may be fewer than it
            // was sent. Only those are settled; the rest are asked for next, so no
            // row goes without a name because two limits fell out of step.
            const named = Math.min(batch.length, Array.isArray(answer.names) ? answer.names.length : 0);
            if (!named) return;
            // Painted where each row is now: removing a file renumbers the rows after it.
            const position = new Map(matchedResults.map((result, index) => [result, index]));
            batch.slice(0, named).forEach(({ result, key }, k) => {
                // A name computed for a scene the row no longer shows is not its name.
                if (_namePreviewKey(result, options) !== key || !position.has(result)) return;
                result._preview_name = answer.names[k] || null;
                result._preview_same = Array.isArray(answer.same) ? answer.same[k] : null;
                result._preview_key = key;
                _paintOutputName(position.get(result), result._preview_name);
                _refreshOrderNote(position.get(result));
            });
            start += named;
        }
    } catch (_) { /* preview is best-effort — cards simply keep the last name */ }
}

// Re-render one row's order-note line (skip pill + order pills) in place.
function _refreshOrderNote(index) {
    const r = matchedResults[index];
    const cb = document.querySelector(`.match-cb[data-index="${index}"]`);
    const noteEl = cb && cb.closest('.match-item')?.querySelector('[data-order-note]');
    if (r && noteEl) _renderOrderNote(noteEl, r, index);
}

// Update one row's chip in place (no re-render). textContent only.
function _paintOutputName(index, name) {
    const cb = document.querySelector(`.match-cb[data-index="${index}"]`);
    const slot = cb && cb.closest('.match-item')?.querySelector('[data-output]');
    if (!slot) return;
    const el = slot.querySelector('[data-output-name]');
    if (name) {
        el.textContent = name;
        el.title = name;
        slot.hidden = false;
    } else {
        slot.hidden = true;
    }
}

// ── Performer ordering: ladies first + per-file ◀ ▶ fallback ──────────────────
// The server sorts female performers to the front at match time (setting
// `performer_order`, default female_first). These helpers add the per-file
// escape hatch: chips with arrows on every matched card, a 1st badge on the
// name {performer} resolves to, an auto/manual pill, and a live rename
// preview via /api/preview-paths. A manual order only mutates result.match —
// Rename and the confirm cache persist it exactly like any other user edit.

// Mirror of the server's _FEMALE_GENDERS (main.py) — keep the two in sync.
const _FEMALE_GENDERS = ['female', 'transgender_female', 'trans female', 'trans_female'];

function _genderGlyph(g) {
    g = (g || '').toLowerCase();
    if (_FEMALE_GENDERS.includes(g)) return { sym: '♀', cls: 'f' };
    if (g === 'male' || g === 'transgender_male' || g === 'trans_male') return { sym: '♂', cls: 'm' };
    return { sym: '•', cls: 'u' };
}

// Build the chip strip inside [data-performers] (textContent only — same XSS
// discipline as the rest of the row) and the order-note line beneath it.
/**
 * Snapshot the selected candidate's own order once, so "Reset to automatic" is
 * exact however many manual moves happen. Cleared whenever another candidate is
 * chosen (F16), so the snapshot always belongs to the scene on the card.
 */
function _seedSuggestedOrder(result) {
    if (result._orig_performers) return;
    const m = result.match;
    result._orig_performers = m.performers.slice();
    result._orig_genders = Array.isArray(m.performer_genders) ? m.performer_genders.slice() : null;
}

/** The current candidate in its suggested order, without the user's reordering. */
function _candidateAsSuggested(result) {
    const m = result.match;
    if (!Array.isArray(result._orig_performers)) return m;
    const suggested = { ...m, performers: result._orig_performers.slice() };
    if (result._orig_genders) suggested.performer_genders = result._orig_genders.slice();
    return suggested;
}

/** Forget everything derived from the candidate a row showed before. */
function _resetCandidateState(result) {
    delete result._orig_performers;
    delete result._orig_genders;
    delete result._flash_performer;
    delete result._preview_name;
    delete result._preview_same;
    delete result._preview_key;
    result.performer_order_manual = false;
}

function _renderPerformerStrip(el, noteEl, result, index) {
    const m = result.match;
    const perfs = m.performers;
    el.textContent = '';
    el.classList.toggle('perf-strip', perfs.length >= 2);
    if (perfs.length < 2) {          // nothing to reorder — plain text as before
        el.textContent = perfs.join(', ');
        return;                      // the order note renders independently
    }
    _seedSuggestedOrder(result);
    const genders = Array.isArray(m.performer_genders) ? m.performer_genders : [];
    perfs.forEach((name, i) => {
        const chip = document.createElement('span');
        chip.className = 'perf-chip' + (i === 0 ? ' is-first' : '');
        if (result._flash_performer === name) chip.classList.add('just-moved');
        const g = _genderGlyph(genders[i]);
        const gEl = document.createElement('span');
        gEl.className = 'perf-g ' + g.cls;
        gEl.textContent = g.sym;
        chip.appendChild(gEl);
        chip.appendChild(document.createTextNode(name));
        if (i === 0) {
            const fb = document.createElement('span');
            fb.className = 'perf-first-badge';
            fb.textContent = t('match.order_first');
            fb.title = t('match.order_first_hint');
            chip.appendChild(fb);
        }
        [[-1, '◀', t('match.move_left', { name })],
         [+1, '▶', t('match.move_right', { name })]].forEach(([d, sym, label]) => {
            const b = document.createElement('button');
            b.type = 'button';
            b.className = 'perf-arrow';
            b.textContent = sym;
            b.title = label;
            b.setAttribute('aria-label', label);
            if (i + d < 0 || i + d >= perfs.length) b.disabled = true;
            b.addEventListener('click', (e) => { e.stopPropagation(); _movePerformer(index, i, d); });
            chip.appendChild(b);
        });
        el.appendChild(chip);
    });
    // Drag to reorder — the same edit as the arrows (see enableChipReorder in
    // core.js for why this is not the HTML5 drag API). The arrows are excluded
    // so they stay clickable.
    enableChipReorder(el, '.perf-chip', '.perf-arrow',
                      (from, to) => _movePerformerTo(index, from, to));

    // The moved chip flashes once after the re-render, then settles.
    if (result._flash_performer) {
        result._flash_performer = null;
        setTimeout(() => {
            el.querySelectorAll('.perf-chip.just-moved')
                .forEach(c => c.classList.remove('just-moved'));
        }, 450);
    }
}

function _renderOrderNote(noteEl, result, index) {
    if (!noteEl) return;
    // Order pills only make sense when the ◀ ▶ strip is active (2+ performers).
    const strip = Array.isArray(result._orig_performers) ||
        (result.match && Array.isArray(result.match.performers) && result.match.performers.length >= 2);
    const manual = strip && result.performer_order_manual === true;
    const autoSort = strip && (localStorage.getItem('amm_performer_order') || 'female_first') === 'female_first';
    // Per-file answer to the toolbar's "Output matches the original path":
    // amber pill on exactly the cards whose name won't change. The file stays
    // put but still gets its metadata, so the user can leave it or untick it.
    const willSkip = result._preview_same === true;
    if (!manual && !autoSort && !willSkip) { noteEl.hidden = true; noteEl.textContent = ''; return; }
    noteEl.textContent = '';
    if (willSkip) {
        const skip = document.createElement('span');
        skip.className = 'perf-order-pill is-skip';
        skip.textContent = t('match.will_skip');
        skip.title = t('match.will_skip_hint');
        noteEl.appendChild(skip);
    }
    if (!manual && !autoSort) { noteEl.hidden = false; return; }
    const pill = document.createElement('span');
    pill.className = 'perf-order-pill ' + (manual ? 'is-manual' : 'is-auto');
    pill.textContent = manual ? t('match.order_manual') : t('match.order_auto');
    noteEl.appendChild(pill);
    if (manual) {
        const reset = document.createElement('button');
        reset.type = 'button';
        reset.className = 'perf-order-reset';
        reset.textContent = t('match.order_reset');
        reset.addEventListener('click', (e) => { e.stopPropagation(); _resetPerformerOrder(index); });
        noteEl.appendChild(reset);
        // (The former per-reorder "Will rename to:" span is gone — the always-on
        // Output chip below the Original line shows the same server-computed
        // name for every card, reorder or not.)
    }
    noteEl.hidden = false;
}

// Move a performer to an arbitrary position. The ◀ ▶ arrows and the drag both
// route through here, so an arrow press and a one-step drag are the same edit
// (for adjacent positions a move IS the old swap). The gender array rides
// along in lockstep — letting the two drift would relabel the ♀/♂ glyphs.
function _movePerformerTo(index, from, to) {
    const r = matchedResults[index];
    const m = r && r.match;
    if (!m || !Array.isArray(m.performers)) return;
    const n = m.performers.length;
    if (from === to || from < 0 || to < 0 || from >= n || to >= n) return;
    m.performers = arrayMove(m.performers, from, to);
    if (Array.isArray(m.performer_genders)) {
        m.performer_genders = arrayMove(m.performer_genders, from, to);
    }
    r.performer_order_manual = true;
    r._flash_performer = m.performers[to];   // the moved name, now at position `to`
    _redrawCard(index);   // Output chips refresh via updateTemplatePreview
}

function _movePerformer(index, i, d) {
    _movePerformerTo(index, i, i + d);
}

function _resetPerformerOrder(index) {
    const r = matchedResults[index];
    const m = r && r.match;
    if (!m || !Array.isArray(r._orig_performers)) return;
    m.performers = r._orig_performers.slice();
    if (r._orig_genders) m.performer_genders = r._orig_genders.slice();
    r.performer_order_manual = false;
    _redrawCard(index);
}

// Wire the per-row "Remove" button. Removing a file hides it from the app for
// this session — it is NOT deleted from disk — so it is no longer matched,
// renamed, or available for manual edit. Shared by the matched and no-match rows.
function _wireRemoveButton(node, orig, iconOnly = false) {
    const removeBtn = node.querySelector('[data-remove]');
    if (!removeBtn) return;
    removeBtn.textContent = iconOnly ? '✕' : `✕ ${t('match.remove')}`;
    removeBtn.title = iconOnly ? `${t('match.remove')} — ${t('match.remove_hint')}` : t('match.remove_hint');
    removeBtn.setAttribute('aria-label', t('match.remove'));
    removeBtn.addEventListener('click', () => removeMatchedFile(orig && orig.path));
}

// Drop a file from the match results AND the scanned list by path, so it stops
// being displayed, matched, renamed, or editable. Does NOT touch the file on
// disk. Selection is preserved across the re-index by remembering paths, so
// removing one row doesn't disturb which other rows stay selected (mirrors the
// post-rename prune in rename.js). A re-scan brings the file back if still there.
function removeMatchedFile(path) {
    if (!path) return;

    // Remember selected match paths (minus the one being removed) to restore after.
    const selMatchPaths = new Set(
        [...selectedMatchIndices].map(i => matchedResults[i] && matchedResults[i].original
            ? matchedResults[i].original.path : null).filter(Boolean)
    );
    selMatchPaths.delete(path);

    // Same for the scanned-list selection, so a later re-Match stays consistent.
    const selScanPaths = new Set(
        [...selectedScannedIndices].map(i => scannedFiles[i] ? scannedFiles[i].path : null).filter(Boolean)
    );
    selScanPaths.delete(path);

    matchedResults = matchedResults.filter(r => !(r.original && r.original.path === path));
    scannedFiles   = scannedFiles.filter(f => f.path !== path);

    selectedMatchIndices = new Set(
        matchedResults.map((r, i) => (r.original && selMatchPaths.has(r.original.path)) ? i : null)
                      .filter(i => i !== null)
    );
    selectedScannedIndices = new Set(
        scannedFiles.map((f, i) => selScanPaths.has(f.path) ? i : null).filter(i => i !== null)
    );

    displayMatches(false);   // re-render the match view without the removed row
    if (typeof showToast === 'function') {
        showToast(t('match.removed'), '', 'info', 1500);
    }
}

// ── "Needs review" queue (Suggested-Fields summary) ──────────────────────────
// Drive a review workflow from the normalized confidence (D7) + evidence
// coverage already on each result, so users can batch-confirm the clearly-good
// matches and focus on the ambiguous middle. Categories:
//   unmatched  – no scene matched
//   confirmed  – user already confirmed it (manual/accepted before, R1/D3)
//   high       – fingerprint-verified, OR ≥80% with enough evidence coverage
//   review     – matched but medium/low confidence, or a high % on sparse
//                evidence (low coverage) → warrants a human glance
const MATCH_REVIEW_COVERAGE_MIN = 0.5;
let matchFilter = 'all';   // all | review | high | confirmed | unmatched

/** Matched and not yet written. A manual save already wrote the file, so a bulk
 *  pick leaves it out; ticking it by hand still renames it again. */
function _awaitsRename(result) {
    return Boolean(result.match) && !result.match.manual_entry;
}

/** The one rule for what is ticked without being asked: a person's earlier
 *  decision, or a High match nothing speaks against. Everything else waits. */
function _startsSelected(result) {
    return _awaitsRename(result) && HIGH_BAND_CATEGORIES.includes(_matchCategory(result));
}

function _matchCategory(result) {
    if (!result.match) return 'unmatched';
    if (result.user_confirmed) return 'confirmed';
    if (result.previous_decision || result.confirmation_unverified) return 'review';
    if (_needsDecision(result)) return 'review';
    // One fingerprint hit, or the scene already on record, with nothing against it.
    if (result.match_method === 'fingerprint' || _isRecordedScene(result)) return 'high';
    const lowCoverage =
        typeof result.coverage === 'number' && result.coverage < MATCH_REVIEW_COVERAGE_MIN;
    if (result.confidence >= CONFIDENCE_HIGH_MIN && !lowCoverage) return 'high';
    return 'review';
}

/** Build the review/category filter bar (select + batch action). */
function _matchFilterBarHtml(counts) {
    const optionHtml = (val, key) =>
        `<option value="${escapeHtml(val)}" ${matchFilter === val ? 'selected' : ''}>${
            escapeHtml(t(key, { n: counts[val] }))
        }</option>`;
    return `
        <div class="match-filter-bar">
            <label class="match-filter-label" for="match-filter">${escapeHtml(t('match.filter_label'))}</label>
            <select id="match-filter" class="glass-select"
                    title="${escapeHtml(t('match.review_hint'))}">
                ${optionHtml('all', 'match.filter_all')}
                ${optionHtml('review', 'match.filter_review')}
                ${optionHtml('high', 'match.filter_high')}
                ${optionHtml('confirmed', 'match.filter_confirmed')}
                ${optionHtml('unmatched', 'match.filter_unmatched')}
            </select>
            <button class="glass-btn match-selecthigh-btn" id="select-high-btn"
                    title="${escapeHtml(t('match.select_high_hint'))}">⚡ ${escapeHtml(t('match.select_high'))}</button>
        </div>`;
}

/** The header's controls. Wired here because the page's CSP blocks inline handlers (A13). */
function _bindMatchHeader() {
    const bind = (id, event, handler) => document.getElementById(id)?.addEventListener(event, handler);
    bind('select-all-matches', 'change', event => toggleSelectAllMatches(event.target.checked));
    bind('write-all-nfo-btn', 'click', () => writeSelectedNfos());
    bind('patch-open-btn', 'click', () => openPatchModal());
    bind('retry-failed-btn', 'click', () => retryFailedLookups());
    bind('match-filter', 'change', event => setMatchFilter(event.target.value));
    bind('select-high-btn', 'click', () => selectHighConfidence());
}

const MATCH_HEADER_ID = 'match-header';
const MATCH_ROWS_ID = 'match-rows';
const MATCH_SHOW_ALL_ID = 'match-show-all';
const MATCH_ZERO_PANEL = '.match-zero-panel';

/** The header's counts and controls, redrawn in place: it is small, and the
 *  cards below it are left alone. */
function _paintMatchHeader() {
    const header = document.getElementById(MATCH_HEADER_ID);
    if (!header) return;
    const matchedCount = matchedResults.filter(m => m.match).length;
    const failures = _lookupFailures().length;

    // Category counts for the filter bar.
    const counts = { all: matchedResults.length, review: 0, high: 0, confirmed: 0, unmatched: 0 };
    matchedResults.forEach(r => { counts[_matchCategory(r)]++; });

    header.innerHTML = `
            <div class="selection-header">
                <label class="select-all-label">
                    <input type="checkbox" id="select-all-matches" ${matchedCount > 0 ? 'checked' : ''}>
                    <span>${escapeHtml(t('match.select_all'))}</span>
                </label>
                <h3>${escapeHtml(t('match.matched_scenes'))} &nbsp;<span class="selection-count" id="match-sel-count">${matchedCount}</span> / ${matchedResults.length} selected <span class="conf-review-reason" id="match-uncertain-count" hidden></span></h3>
                <button class="glass-btn match-writeall-btn" id="write-all-nfo-btn">📄 ${escapeHtml(t('match.write_selected_nfos'))}</button>
                <button class="glass-btn match-writeall-btn" id="patch-open-btn" type="button">${escapeHtml(t('patch.button'))}</button>
                ${failures ? `<button class="glass-btn match-writeall-btn" id="retry-failed-btn" type="button">↻ ${escapeHtml(t('match.retry_failed', { n: failures }))}</button>` : ''}
            </div>
            ${matchedCount > 0 ? _matchFilterBarHtml(counts) : ''}`;
    _bindMatchHeader();
}

/** The rows the active filter lists, each with its place in matchedResults. */
function _listedMatches() {
    const items = matchedResults.map((result, index) => ({ result, index }));
    return matchFilter === 'all' ? items : items.filter(item => _matchCategory(item.result) === matchFilter);
}

const MATCH_WAITING_CLASS = 'match-placeholder';
const CURRENT_CARD_CLASS = 'is-current';
// How far beyond the screen, in screens, a waiting row's card is built.
const MATCH_BUILD_AHEAD_SCREENS = 1;
let _matchCardWatcher = null;   // builds waiting rows' cards as they near the screen

/** Mark `card` as the one the review is on; it can then take the focus. */
function _markCurrentCard(card) {
    card.classList.add(CURRENT_CARD_CLASS);
    card.setAttribute('aria-current', 'true');
    card.tabIndex = -1;
}

/** A row of the expanded list whose card is not built yet: it holds the row's
 *  place and its file name, so the page can still be searched for it. */
function _waitingCard({ result, index }) {
    const card = document.createElement('div');
    card.id = `match-item-${index}`;
    card.dataset.index = index;
    card.className = `match-item glass-panel ${MATCH_WAITING_CLASS}`;
    card.textContent = [(result.original || {}).filename, result.match && result.match.title].filter(Boolean).join(' — ');
    return card;
}

/** Build the card of a waiting row where it stands; any other card is returned as it is. */
function _buildWaitingCard(card) {
    if (!card.classList.contains(MATCH_WAITING_CLASS) || !card.isConnected) return card;
    const index = parseInt(card.dataset.index, 10);
    const built = _buildMatchRow({ result: matchedResults[index], index });
    if (_matchCardWatcher) _matchCardWatcher.unobserve(card);
    card.replaceWith(built);
    return built;
}

/** Watch waiting rows and build each one's card when it comes within a screen
 *  of being seen. A list of thousands then costs what is looked at, not its length. */
function _watchWaitingCards(cards) {
    if (!_matchCardWatcher) {
        _matchCardWatcher = new IntersectionObserver(entries => {
            const near = entries.filter(entry => entry.isIntersecting).map(entry => entry.target);
            if (!near.length) return;
            near.forEach(_buildWaitingCard);
            _updateMatchUI();
            _refreshNamePreviews();
        }, { rootMargin: `${MATCH_BUILD_AHEAD_SCREENS * 100}% 0px` });
    }
    cards.forEach(card => _matchCardWatcher.observe(card));
}

/** Draw `items` as cards up to the list's cap. The rest wait behind "Show all",
 *  which says how many there are; once asked for, each is listed at once and
 *  its card built when it nears the screen. */
function _drawMatchCards(items) {
    const host = document.getElementById(MATCH_ROWS_ID);
    const listed = host.querySelectorAll(':scope > .match-item').length;
    const built = host.querySelectorAll(`:scope > .match-item:not(.${MATCH_WAITING_CLASS})`).length;
    const room = Math.max(0, MATCH_RENDER_CAP - built);
    const cards = document.createDocumentFragment();
    items.slice(0, room).forEach(item => cards.appendChild(_buildMatchRow(item)));
    const rest = items.slice(room);
    document.getElementById(MATCH_SHOW_ALL_ID)?.remove();
    if (_matchListExpanded) {
        const waiting = rest.map(_waitingCard);
        cards.append(...waiting);
        host.appendChild(cards);
        _watchWaitingCards(waiting);
        return;
    }
    host.appendChild(cards);
    const hidden = _listedMatches().length - listed - Math.min(room, items.length);
    if (hidden <= 0) return;
    const more = document.createElement('button');
    more.id = MATCH_SHOW_ALL_ID;
    more.className = 'glass-btn show-all-btn';
    more.textContent = t('scan.show_all', { count: hidden });
    more.addEventListener('click', () => {
        _matchListExpanded = true;   // later redraws keep it expanded
        const shown = host.querySelectorAll(':scope > .match-item').length;
        _drawMatchCards(_listedMatches().slice(shown));
        _updateMatchUI();
        updateTemplatePreview();
    });
    host.appendChild(more);
}

/** New results can be added below the cards already drawn only when the list
 *  shows every row in arrival order and already has its header and filter bar. */
function _canAppendMatchCards(alreadyListed) {
    const hasCards = document.getElementById(MATCH_ROWS_ID) !== null && alreadyListed > 0;
    const hadMatches = matchedResults.slice(0, alreadyListed).some(result => result.match);
    return hasCards && hadMatches && matchFilter === 'all' && !resultsContainer.querySelector(MATCH_ZERO_PANEL);
}

/** Results that arrived during a run: their cards go below the ones already
 *  there, which keep their focus, scroll position and open alternatives. */
function _appendMatchCards(alreadyListed) {
    markReviewChanged();
    _paintMatchHeader();
    _drawMatchCards(matchedResults.slice(alreadyListed).map((result, offset) => ({ result, index: alreadyListed + offset })));
    _updateMatchUI();
    updateTemplatePreview();
}

/** One row changed: redraw its card where it stands. Falls back to the whole
 *  list when the card is not drawn or the change moves it out of the filter. */
function _redrawCard(index) {
    const card = document.getElementById(`match-item-${index}`);
    const result = matchedResults[index];
    const staysListed = Boolean(result) && (matchFilter === 'all' || _matchCategory(result) === matchFilter);
    if (!card || !staysListed || resultsContainer.querySelector(MATCH_ZERO_PANEL)) {
        displayMatches(false);
        return;
    }
    markReviewChanged();
    const focus = _resultsFocusKey();
    const redrawn = _buildMatchRow({ result, index });
    // Still the card the review is on, if it was.
    if (card.classList.contains(CURRENT_CARD_CLASS)) _markCurrentCard(redrawn);
    if (_matchCardWatcher) _matchCardWatcher.unobserve(card);
    card.replaceWith(redrawn);
    _paintMatchHeader();
    _updateMatchUI();
    _restoreResultsFocus(focus);
    updateTemplatePreview();
}

function displayMatches(resetSelection = true) {
    markReviewChanged();
    if (_matchCardWatcher) _matchCardWatcher.disconnect();   // the rows it watched are about to go
    // A full render (new results) selects the settled matches and shows the
    // unfiltered list; filter/select re-renders pass false to preserve both.
    if (resetSelection) {
        selectedMatchIndices = new Set(
            matchedResults.map((r, i) => _startsSelected(r) ? i : null).filter(i => i !== null)
        );
        matchFilter = 'all';
    }
    const matchedCount = matchedResults.filter(m => m.match).length;

    // Header panel (small) redrawn on its own; rows are cloned from <template>
    // and drawn with windowing below.
    const header = document.createElement('div');
    header.id = MATCH_HEADER_ID;
    header.className = 'glass-panel match-header-panel';
    resultsContainer.replaceChildren(header);
    _paintMatchHeader();

    // Zero-result guidance: a single top-level explanation instead of a wall of
    // red "no match" rows.
    if (matchedCount === 0) {
        resultsContainer.insertAdjacentHTML('beforeend',
            `<div class="glass-panel match-zero-panel">${
                _emptyStateHtml('🔍',
                    t('empty.match_title', { total: matchedResults.length }),
                    t('empty.match_subtitle'))
            }</div>`);
    }

    // Apply the active filter (selection is unaffected — only what's shown).
    const items = _listedMatches();

    // Empty filtered view (e.g. "Needs review" with nothing to review).
    if (matchedCount > 0 && items.length === 0) {
        resultsContainer.insertAdjacentHTML('beforeend',
            `<div class="glass-panel match-zero-panel">${
                _emptyStateHtml('✅', t('match.filter_empty_title'), t('match.filter_empty_subtitle'))
            }</div>`);
    }

    const rowsHost = document.createElement('div');
    rowsHost.id = MATCH_ROWS_ID;
    resultsContainer.appendChild(rowsHost);
    _drawMatchCards(items);

    _updateMatchUI();
    updateTemplatePreview();   // matched data available — preview is now most accurate
}

/** Filter the visible match rows by category (selection is preserved). */
function setMatchFilter(value) {
    matchFilter = value;
    displayMatches(false);
}

/** Batch-select only the high-confidence matches for a one-click rename. */
function selectHighConfidence() {
    selectedMatchIndices = new Set(
        matchedResults
            .map((r, i) => (_awaitsRename(r) && _matchCategory(r) === 'high') ? i : null)
            .filter(i => i !== null)
    );
    resultsContainer.querySelectorAll('.match-cb[data-index]:not([disabled])').forEach(box => {
        box.checked = selectedMatchIndices.has(parseInt(box.dataset.index, 10));
    });
    _updateMatchUI();
    showToast(t('match.selected_high', { n: selectedMatchIndices.size }), '', 'info');
}

// ═══ Matched-file selection ═══
function toggleSelectAllMatches(checked) {
    if (checked) {
        selectedMatchIndices = new Set(
            matchedResults.map((r, i) => r.match ? i : null).filter(i => i !== null)
        );
    } else {
        selectedMatchIndices = new Set();
    }
    document.querySelectorAll('.match-cb:not([disabled])').forEach(cb => cb.checked = checked);
    _updateMatchUI();
}

function toggleMatchFile(index, checked) {
    if (!checked) {
        selectedMatchIndices.delete(index);
        _updateMatchUI();
        return;
    }
    // Ticking one row by hand is the decision an open suggestion waits for.
    matchedResults[index].approved = true;
    selectedMatchIndices.add(index);
    _updateMatchUI();
}

function _updateMatchUI() {
    const sel         = selectedMatchIndices.size;
    const matchedTotal= matchedResults.filter(r => r.match).length;
    const countEl     = document.getElementById('match-sel-count');
    const selectAll   = document.getElementById('select-all-matches');
    if (countEl)   countEl.textContent    = sel;
    const uncertain = [...selectedMatchIndices]
        .filter(i => matchedResults[i] && _matchCategory(matchedResults[i]) === 'review').length;
    const uncertainEl = document.getElementById('match-uncertain-count');
    if (uncertainEl) {
        uncertainEl.textContent = t('match.uncertain_included', { n: uncertain });
        uncertainEl.hidden = uncertain === 0;
    }
    if (selectAll) {
        selectAll.checked       = sel === matchedTotal;
        selectAll.indeterminate = sel > 0 && sel < matchedTotal;
    }
    // Dim un-selected rows
    matchedResults.forEach((r, i) => {
        if (!r.match) return;
        const row = document.getElementById(`match-item-${i}`);
        if (row) row.classList.toggle('unselected', !selectedMatchIndices.has(i));
    });
    // Renaming waits for matching: a running match is still adding results.
    btnRename.disabled = sel === 0 || _matchInProgress;
}

