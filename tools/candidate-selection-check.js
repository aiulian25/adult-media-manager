#!/usr/bin/env node
/**
 * Regression guard: everything a match card shows belongs to the chosen candidate.
 *
 *   node tools/candidate-selection-check.js [path/to/match.js]
 *
 * No browser, no server: the real selection, reorder, reset and name-preview
 * functions run against stub rows. Choosing a runner-up used to keep the first
 * candidate's "automatic order", so Reset put that scene's performers onto it.
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(process.argv[2]
    || path.join(__dirname, '..', 'app', 'static', 'js', 'match.js'), 'utf8');

function extract(name) {
    const start = source.search(new RegExp(`(async )?function ${name}\\s*\\(`));
    if (start < 0) return '';
    let depth = 0;
    for (let index = source.indexOf('{', start); index < source.length; index++) {
        if (source[index] === '{') depth++;
        else if (source[index] === '}' && --depth === 0) return source.slice(start, index + 1);
    }
    return '';
}

// The released code seeded the snapshot inside the render; this does what it did.
const SEED_FALLBACK = `function _seedSuggestedOrder(result) {
    if (result._orig_performers) return;
    result._orig_performers = result.match.performers.slice();
    result._orig_genders = Array.isArray(result.match.performer_genders)
        ? result.match.performer_genders.slice() : null;
}`;

const settle = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };
const failures = [];
const check = (ok, label, detail = '') => {
    console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? ` — ${detail}` : ''}`);
    if (!ok) failures.push(label);
};

function page(confirm = { ok: true }) {
    const pending = [];
    const toasts = [];
    const sandbox = {
        matchedResults: [], selectedMatchIndices: new Set(), displayMatches() {}, _redrawCard() {}, t: key => key,
        showToast: title => toasts.push(title),
        arrayMove: (a, f, t) => { const c = [...a]; c.splice(t, 0, c.splice(f, 1)[0]); return c; },
        template: { value: '{performers}' }, flatRename: { checked: false },
        previewFileData: o => o, _performerLimit: () => null,
        _paintOutputName() {}, _refreshOrderNote() {}, _namePreviewGeneration: 0, NAME_PREVIEW_BATCH: 500,
        resultsContainer: { querySelectorAll: () => [] },
        setTimeout: () => 0, clearTimeout() {},
        fetch: (url, options) => {
            if (url === '/api/confirm-match') {
                return confirm instanceof Error ? Promise.reject(confirm) : Promise.resolve(confirm);
            }
            return new Promise(resolve => pending.push({ body: JSON.parse(options.body), resolve }));
        },
    };
    vm.createContext(sandbox);
    const seed = extract('_seedSuggestedOrder') || SEED_FALLBACK;
    vm.runInContext([seed, '_candidateAsSuggested', '_resetCandidateState', '_withLockedFields', 'useAlternative', '_confirmOnServer',
                     '_movePerformerTo', '_resetPerformerOrder', '_namePreviewKey', '_rowsWithoutName',
                     '_namePreviewBatch', '_fetchNamePreviews']
        .map(name => (name.startsWith('function') ? name : extract(name))).join('\n\n'), sandbox);
    const seedRow = () => vm.runInContext('_seedSuggestedOrder(matchedResults[0])', sandbox);
    return { sandbox, pending, toasts, seedRow, row: () => sandbox.matchedResults[0] };
}

const sceneA = () => ({ id: 'a', title: 'A', performers: ['Ann', 'Bob'], performer_genders: ['female', 'male'] });
const sceneB = () => ({ id: 'b', title: 'B', performers: ['Cy', 'Dee', 'Eve'], performer_genders: ['male', 'female', 'female'] });

function start(p, a = sceneA(), b = sceneB()) {
    p.sandbox.matchedResults.push({ original: { oshash: '0123456789abcdef', path: '/m/x.mp4' },
                                    match: a, alternatives: [b] });
    p.seedRow();   // the card was drawn once with A
}

(async () => {
    console.log('A, reordered, then B, then reset');
    let p = page();
    start(p);
    p.sandbox._movePerformerTo(0, 0, 1);
    p.sandbox.useAlternative(0, 0);
    p.seedRow();   // the card is drawn again, now with B
    p.sandbox._movePerformerTo(0, 0, 2);
    p.sandbox._resetPerformerOrder(0);
    check(p.row().match.id === 'b', 'the card shows B');
    check(JSON.stringify(p.row().match.performers) === '["Cy","Dee","Eve"]', "reset restores B's own order",
          JSON.stringify(p.row().match.performers));
    check(JSON.stringify(p.row().match.performer_genders) === '["male","female","female"]', "and B's genders",
          JSON.stringify(p.row().match.performer_genders));

    console.log('switching back and forth');
    p = page();
    start(p);
    p.sandbox._movePerformerTo(0, 0, 1);
    p.sandbox.useAlternative(0, 0);
    check(p.row().performer_order_manual === false, "B does not start out as manually ordered");
    check(JSON.stringify(p.row().alternatives[0].performers) === '["Ann","Bob"]',
          'A goes back to the list in its suggested order', JSON.stringify(p.row().alternatives[0].performers));
    check(JSON.stringify(p.row().alternatives[0].performer_genders) === '["female","male"]', 'with its genders aligned');
    p.seedRow();
    p.sandbox.useAlternative(0, 0);
    p.seedRow();
    p.sandbox._resetPerformerOrder(0);
    check(p.row().match.id === 'a' && JSON.stringify(p.row().match.performers) === '["Ann","Bob"]',
          'choosing A again gives A as suggested');

    console.log('no genders, too few performers');
    p = page();
    start(p, sceneA(), { id: 'c', title: 'C', performers: ['Fay', 'Gus'] });
    p.sandbox.useAlternative(0, 0);
    p.seedRow();
    p.sandbox._movePerformerTo(0, 0, 1);
    p.sandbox._resetPerformerOrder(0);
    check(JSON.stringify(p.row().match.performers) === '["Fay","Gus"]', 'reset works without genders');
    check(p.row().match.performer_genders === undefined, "and gives C no one else's genders",
          JSON.stringify(p.row().match.performer_genders));
    p = page();
    start(p, sceneA(), { id: 'd', title: 'D', performers: [] });
    p.sandbox.useAlternative(0, 0);
    p.sandbox._resetPerformerOrder(0);
    check(JSON.stringify(p.row().match.performers) === '[]', 'a candidate with no performers stays empty',
          JSON.stringify(p.row().match.performers));

    console.log('the output name');
    p = page();
    start(p);
    p.row()._preview_name = 'Ann, Bob.mp4';
    const aPreview = p.sandbox._fetchNamePreviews();
    await settle();
    p.sandbox.useAlternative(0, 0);
    check(p.row()._preview_name === undefined, "A's name is not shown on B");
    p.pending[0].resolve({ ok: true, json: async () => ({ names: ['Ann, Bob.mp4'], same: [false] }) });
    await aPreview;
    check(p.row()._preview_name === undefined, 'and a late answer computed for A is not applied to B',
          String(p.row()._preview_name));
    const bPreview = p.sandbox._fetchNamePreviews();
    await settle();
    check(p.pending[1].body.operations[0].scene_data.id === 'b', 'the next preview asks about B');
    p.pending[1].resolve({ ok: true, json: async () => ({ names: ['Cy, Dee, Eve.mp4'], same: [false] }) });
    await bPreview;
    check(p.row()._preview_name === 'Cy, Dee, Eve.mp4', "B's own name is shown");

    console.log('a confirmation that fails');
    p = page({ ok: false, statusText: 'Bad Request' });
    start(p);
    p.sandbox.useAlternative(0, 0);
    await settle();
    check(p.row().user_confirmed === false && p.toasts.length === 1, 'is reported and not shown as confirmed');
    check(p.row().match.id === 'b', 'while B stays chosen');

    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — every card shows only the candidate that was chosen.');
})().catch((error) => { console.error('ERROR:', error.stack); process.exit(1); });
