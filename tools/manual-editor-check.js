#!/usr/bin/env node
/**
 * Regression guard: a manual edit's late answers stay with the file they were for.
 *
 *   node tools/manual-editor-check.js
 *
 * No browser, no server: the real manual.js runs against a stand-in page and a
 * server whose answers the test releases by hand, in any order. The editor used
 * to read whichever file was open when an answer arrived, so a slow fetch, thumbnail
 * run or save for file A could land in file B's editor or row.
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const MANUAL_JS = process.argv[2]
    || path.join(__dirname, '..', 'app', 'static', 'js', 'manual.js');

function element() {
    const classes = new Set();
    return {
        value: '', textContent: '', innerHTML: '', checked: false, disabled: false, style: {},
        classList: {
            add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c),
            toggle: (c, on) => (on ?? !classes.has(c)) ? classes.add(c) : classes.delete(c),
        },
        focus() {}, appendChild() {}, append() {}, replaceChildren() {}, addEventListener() {}, setAttribute() {},
        querySelectorAll: () => [],
    };
}

function page() {
    const elements = new Map();
    const byId = id => {
        if (!elements.has(id)) elements.set(id, element());
        return elements.get(id);
    };
    const pending = [];        // requests the test answers by hand
    const requests = [];
    const toasts = [];
    let displayed = 0;
    const sandbox = {
        console: { log() {}, warn() {}, error() {} },
        document: {
            getElementById: byId,
            querySelectorAll: () => [],
            createElement: () => element(),
            createTextNode: () => ({}),
        },
        setTimeout: () => 0, clearTimeout() {},
        AbortController: class { constructor() { this.signal = {}; } abort() {} },
        navigator: { onLine: true },
        fetch: (url, options = {}) => new Promise((resolve) => {
            const body = options.body ? JSON.parse(options.body) : null;
            requests.push({ url, body });
            pending.push({ url, body, resolve });
        }),
        t: (key, values) => (values ? `${key}:${JSON.stringify(values)}` : key),
        showToast: (title, message) => toasts.push({ title, message }),
        showStatus() {}, showBgJob() {}, hideBgJob() {},
        displayMatches: () => { displayed++; },
        escapeHtml: s => s, enableChipReorder() {}, arrayMove: (a, f, t) => { const c = [...a]; c.splice(t, 0, c.splice(f, 1)[0]); return c; },
        _getEmbedMode: () => 'nfo_only', _newOperationId: () => `op${requests.length}`,
        _conflictPolicy: () => 'suffix', _performerLimit: () => 3,
        _pollEmbedStatus() {},
        template: { value: '{title}' }, flatRename: { checked: false },
        manualEditModal: byId('manual-edit-modal'),
    };
    vm.createContext(sandbox);
    vm.runInContext(`
        let currentManualFile = null; let matchedResults = [];
        let manualPerformers = []; let manualTags = []; let generatedThumbnails = []; let selectedThumbnailIndex = null;
    `, sandbox);
    vm.runInContext(fs.readFileSync(MANUAL_JS, 'utf8'), sandbox);
    const run = code => vm.runInContext(code, sandbox);
    const answer = async (match, status, body) => {
        const index = pending.findIndex(request => request.url.includes(match));
        if (index < 0) throw new Error(`no pending request for ${match}`);
        const [request] = pending.splice(index, 1);
        request.resolve({ ok: status < 400, status, json: async () => body });
        await settle();
    };
    return { sandbox, byId, run, answer, pending, requests, toasts, displayed: () => displayed };
}

// The released editor had no close hook; closing was only hiding the modal.
const close = p => (p.sandbox.closeManualEditor ? p.sandbox.closeManualEditor() : p.sandbox.manualEditModal.classList.add('hidden'));
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(r => setImmediate(r)); };
const FILE_A = { path: '/m/a.mp4', filename: 'a.mp4', name: 'a.mp4', clean_name: 'a' };
const FILE_B = { path: '/m/b.mp4', filename: 'b.mp4', name: 'b.mp4', clean_name: 'b' };
const SCENE = {
    id: 'scene-1', source: 'stashdb', title: 'Original Title', site: 'Studio', network: 'Network',
    performers: ['Ann', 'Bea'], performer_genders: ['FEMALE', 'MALE'], release_date: '2020-01-02',
    tags: ['tag-1'], description: 'Synopsis', poster_url: 'https://img/p.jpg', fanart_url: 'https://img/f.jpg',
    url: 'https://stashdb/scenes/1', code: 'CODE-1', director: 'Dir', duration: 1800,
};
const saved = (request, extra = {}) => ({
    success: true, new_path: request.body.file_path, embed_job_id: null, rename_note: null, companions: [],
    thumbnail_url: null,
    metadata: { title: request.body.title, site: request.body.site, performers: request.body.performers,
                release_date: request.body.release_date, tags: request.body.tags, quality: request.body.quality,
                description: request.body.description, id: request.body.scene_id || 'manual',
                source: request.body.source || 'manual', url: request.body.url,
                poster_url: request.body.poster_url, fanart_url: request.body.fanart_url },
    ...extra,
});

const failures = [];
const check = (ok, label, detail = '') => {
    console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? ` — ${detail}` : ''}`);
    if (!ok) failures.push(label);
};

async function lateFetch() {
    console.log('a late fetch for A');
    const p = page();
    p.sandbox.openManualEditModal(FILE_A);
    p.byId('manual-stashdb-url').value = 'https://stashdb/scenes/9';
    p.sandbox.fetchStashDBScene();
    p.sandbox.openManualEditModal(FILE_B);
    await p.answer('/api/stashdb/scene', 200, { scene: { ...SCENE, title: 'From A fetch', id: 'a-scene' } });
    check(p.byId('manual-title').value === 'b', "does not fill B's editor", p.byId('manual-title').value);
    check(p.run('manualSceneId') === null, "does not give B A's provider id");
    check(p.byId('manual-stashdb-fetch').disabled === false, "leaves B's Fetch button usable");

    close(p);
    p.sandbox.openManualEditModal(FILE_A);
    p.byId('manual-tpdb-url').value = 'x';
    p.sandbox.fetchTPDBScene();
    close(p);
    await p.answer('/api/tpdb/scene', 200, { scene: { title: 'Late' } });
    check(p.byId('manual-title').value === 'a', 'an answer after closing changes nothing');
}

async function lateThumbnails() {
    console.log('late thumbnails for A');
    const p = page();
    p.sandbox.openManualEditModal(FILE_A);
    p.sandbox.generateThumbnails();
    p.sandbox.openManualEditModal(FILE_B);
    await p.answer('/api/extract-thumbnails', 200, { thumbnails: [{ data: 'A-frame', timestamp: 1 }] });
    check(p.run('generatedThumbnails.length') === 0, "B does not get A's frames");
    check(!p.byId('manual-thumbnails-grid').innerHTML.includes('A-frame'), "B's grid is untouched");
}

async function lateSave() {
    console.log('a late save for A');
    const p = page();
    p.run(`matchedResults.push({ original: ${JSON.stringify(FILE_A)}, match: { title: 'old A' }, confidence: 50 },
                               { original: ${JSON.stringify(FILE_B)}, match: { title: 'old B' }, confidence: 50 })`);
    p.sandbox.openManualEditModal(FILE_A);
    p.byId('manual-title').value = 'A saved';
    const save = p.sandbox.saveManualMetadata();
    await settle();
    p.sandbox.openManualEditModal(FILE_B);
    p.byId('manual-title').value = 'B being typed';
    const request = p.pending[0];
    await p.answer('/api/save-manual-metadata', 200, saved(request, { new_path: '/m/A saved.mp4' }));
    await save;
    const rows = p.run('matchedResults');
    check(rows[0].match.title === 'A saved' && rows[0].original.path === '/m/A saved.mp4', "A's row gets A's result and new path");
    check(rows[1].match.title === 'old B' && rows[1].original.path === '/m/b.mp4', "B's row is untouched");
    check(p.run('currentManualFile.path') === '/m/b.mp4', 'the open editor still edits B');
    check(p.byId('manual-title').value === 'B being typed', "B's form is untouched");
    check(request.body.file_path === '/m/a.mp4', 'the request was for A');
}

async function fieldsKept() {
    console.log('a one-field edit keeps the scene');
    const p = page();
    p.run(`matchedResults.push({ original: ${JSON.stringify(FILE_A)}, match: ${JSON.stringify(SCENE)}, confidence: 90 })`);
    p.sandbox.openManualEditModal(FILE_A, SCENE);
    check(p.byId('manual-title').value === 'Original Title', 'the editor opens on the chosen scene');
    check(p.byId('manual-description').value === 'Synopsis', 'including its description');
    p.byId('manual-title').value = 'New Title';
    p.sandbox._moveManualPerformerTo(0, 1);
    const save = p.sandbox.saveManualMetadata();
    await settle();
    const request = p.pending[0];
    for (const [field, value] of [['scene_id', 'scene-1'], ['source', 'stashdb'], ['description', 'Synopsis'],
        ['poster_url', SCENE.poster_url], ['fanart_url', SCENE.fanart_url], ['url', SCENE.url],
        ['release_date', '2020-01-02'], ['site', 'Studio']]) {
        check(request.body[field] === value, `the save sends ${field}`, String(request.body[field]));
    }
    check(JSON.stringify(request.body.tags) === '["tag-1"]', 'and the tags');
    check(JSON.stringify(request.body.performers) === '["Bea","Ann"]', 'and the new performer order');
    await p.answer('/api/save-manual-metadata', 200, saved(request));
    await save;
    const match = p.run('matchedResults[0].match');
    check(match.title === 'New Title', 'the row has the edit');
    for (const field of ['code', 'director', 'network', 'duration', 'id', 'source', 'description', 'url']) {
        check(match[field] === (field === 'id' ? 'scene-1' : SCENE[field]), `the row keeps ${field}`, String(match[field]));
    }
    check(JSON.stringify(match.performer_genders) === '["MALE","FEMALE"]', 'genders follow their performers',
        JSON.stringify(match.performer_genders));
    check(p.run('matchedResults[0].confidence') === 100, 'a manual save is confirmed');
    p.sandbox.openManualEditModal(p.run('matchedResults[0].original'), match);
    check(p.byId('manual-title').value === 'New Title' && p.run('manualSceneId') === 'scene-1',
        'reopening shows the saved scene with its provider link');
}

async function sameFileSaves() {
    console.log('two saves of one file');
    const p = page();
    p.run(`matchedResults.push({ original: ${JSON.stringify(FILE_A)}, match: { title: 'old' }, confidence: 50 })`);
    p.sandbox.openManualEditModal(FILE_A);
    p.byId('manual-title').value = 'First';
    const first = p.sandbox.saveManualMetadata();
    await settle();
    p.sandbox.openManualEditModal(FILE_A);
    p.byId('manual-title').value = 'Second';
    const second = p.sandbox.saveManualMetadata();
    await settle();
    check(p.pending.length === 1, 'the second waits for the first');
    await p.answer('/api/save-manual-metadata', 200, saved(p.pending[0], { new_path: '/m/First.mp4' }));
    await settle();
    check(p.pending.length === 1 && p.pending[0].body.file_path === '/m/First.mp4',
        'then goes to where the first renamed the file', p.pending[0]?.body.file_path);
    await p.answer('/api/save-manual-metadata', 200, saved(p.pending[0]));
    await Promise.all([first, second]);
    const rows = p.run('matchedResults');
    check(rows.length === 1 && rows[0].match.title === 'Second', 'one row, with the later edit');
}

async function failedSave() {
    console.log('a failed save');
    const p = page();
    p.run(`matchedResults.push({ original: ${JSON.stringify(FILE_A)}, match: { title: 'old' }, confidence: 50 })`);
    p.sandbox.openManualEditModal(FILE_A);
    p.byId('manual-title').value = 'Typed carefully';
    p.byId('manual-description').value = 'Long synopsis';
    const save = p.sandbox.saveManualMetadata();
    await settle();
    await p.answer('/api/save-manual-metadata', 409, { detail: 'Another operation is working on this file.' });
    await save;
    const toast = p.toasts[p.toasts.length - 1];
    check(toast.title.includes('a.mp4'), 'the error names the file', toast.title);
    check(toast.message.includes('Another operation'), 'and gives the reason');
    check(p.run('matchedResults[0].match.title') === 'old', 'the row is not changed');
    p.sandbox.openManualEditModal(FILE_B);
    check(p.byId('manual-title').value === 'b', 'another file opens normally');
    p.sandbox.openManualEditModal(FILE_A);
    check(p.byId('manual-title').value === 'Typed carefully' && p.byId('manual-description').value === 'Long synopsis',
        'editing A again brings the draft back');
    const retry = p.sandbox.saveManualMetadata();
    await settle();
    await p.answer('/api/save-manual-metadata', 200, saved(p.pending[0]));
    await retry;
    p.sandbox.openManualEditModal(FILE_A);
    check(p.byId('manual-title').value === 'a', 'after a successful save the draft is gone');
}

(async () => {
    // Each scenario reports on its own, so one that cannot run doesn't hide the rest.
    for (const scenario of [lateFetch, lateThumbnails, lateSave, fieldsKept, sameFileSaves, failedSave]) {
        try {
            await scenario();
        } catch (error) {
            check(false, `${scenario.name} ran to the end`, error.message);
        }
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log("\nOK — each manual edit's answers reach only its own file.");
})().catch((error) => { console.error('ERROR:', error.stack); process.exit(1); });
