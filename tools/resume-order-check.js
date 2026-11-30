#!/usr/bin/env node
/**
 * Regression guard: the Resume offer must never start a second batch over a
 * running one.
 *
 *   node tools/resume-order-check.js
 *
 * Exit 0 = pass, 1 = fail. Pure logic: no browser, no server, no puppeteer —
 * the real _showResumeBanner is extracted from core.js and run against stubs.
 *
 * Why this file exists
 * --------------------
 * Two things happen when the page loads: the app re-attaches to an embed job
 * that was running, and it offers to resume a rename queue left by an
 * interrupted batch. They ran in the WRONG ORDER — the banner was built first,
 * so _embedJobActive() was still false when it decided what to offer.
 *
 * The result was the worst possible screen for the case this whole feature is
 * about: a user returns mid-batch and is shown a big Resume button that
 * re-submits every queued operation ON TOP of the files the server is still
 * writing. Two rename passes over the same paths, and (before B5) two pollers
 * fighting over one banner.
 *
 * What is asserted
 * ----------------
 *   • load order: the embed re-attach happens BEFORE the banner is built;
 *   • with a job live, Resume is offered disabled and says what it waits for;
 *   • clicking it anyway does nothing — the disabled attribute is UI state,
 *     not a guarantee, and a job can start after the banner was drawn;
 *   • with no job live, Resume works exactly as before;
 *   • the banner is rebuildable, so a job ending re-enables it in place;
 *   • Discard still clears the queue whether or not a job is running.
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const DIR = path.join(__dirname, '..', 'app', 'static', 'js');
const coreSrc = fs.readFileSync(path.join(DIR, 'core.js'), 'utf8');
const renameSrc = fs.readFileSync(path.join(DIR, 'rename.js'), 'utf8');

const failures = [];
function check(ok, label, detail) {
    console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? '  — ' + detail : ''}`);
    if (!ok) failures.push(label);
}

function extract(src, name) {
    const start = src.search(new RegExp(`(async )?function ${name}\\s*\\(`));
    if (start < 0) throw new Error(`${name} not found`);
    let depth = 0;
    for (let j = src.indexOf('{', start); j < src.length; j++) {
        if (src[j] === '{') depth++;
        else if (src[j] === '}' && --depth === 0) return src.slice(start, j + 1);
    }
    throw new Error(`${name}: unbalanced braces`);
}

/** Minimal DOM: enough for the banner's createElement/appendChild/remove. */
function makeElement(tag) {
    return {
        tagName: tag, id: '', className: '', textContent: '', title: '',
        disabled: false, style: { cssText: '', opacity: '', cursor: '' },
        children: [], _handlers: {}, firstChild: null,
        appendChild(c) { this.children.push(c); if (!this.firstChild) this.firstChild = c; return c; },
        insertBefore(c) { this.children.unshift(c); this.firstChild = c; return c; },
        addEventListener(ev, fn) { this._handlers[ev] = fn; },
        remove() { if (this._parent) this._parent.children =
            this._parent.children.filter((x) => x !== this); },
        click() { if (this._handlers.click) this._handlers.click(); },
    };
}

function run({ jobActive, queue }) {
    const state = { renamed: null, savedQueue: undefined, byId: {} };
    const body = makeElement('body');

    const sandbox = {
        console: { warn: () => {}, log: () => {} },
        t: (k) => k,
        document: {
            createElement: makeElement,
            getElementById: (id) => state.byId[id] || null,
            body,
            documentElement: { style: { setProperty() {} } },
        },
        RESUME_BANNER_HEIGHT_PROPERTY: '--resume-banner-height',
        _loadRenameQueue: () => queue,
        _saveRenameQueue: (ops, action) => { state.savedQueue = { ops, action }; },
        _doRename: (ops, action, mode) => { state.renamed = { ops, action, mode }; },
        _conflictPolicy: () => 'suffix',
        _embedJobActive: () => jobActive,
        _embedPollJobId: jobActive ? 'job' : null,
        _discoverEmbedJobs: async () => {},
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(extract(coreSrc, '_showResumeBanner'), sandbox);

    // appendChild on body must register the banner for getElementById.
    const realAppend = body.appendChild.bind(body);
    body.appendChild = (c) => { c._parent = body; if (c.id) state.byId[c.id] = c; return realAppend(c); };

    sandbox._showResumeBanner();
    const banner = state.byId['resume-banner'] || null;
    return { state, banner, body, sandbox };
}

/** Depth-first search of the fake DOM for the first element matching pred. */
function find(node, pred) {
    if (pred(node)) return node;
    for (const c of node.children || []) {
        const hit = find(c, pred);
        if (hit) return hit;
    }
    return null;
}
const QUEUE = { operations: [{ old_path: '/m/a.mp4' }, { old_path: '/m/b.mp4' }],
                actionType: 'move', embedMode: 'embed' };

(async () => {
    console.log('load order: re-attach runs before the banner is built\n');
    // Assert on the shipped source: the re-attach must appear earlier in the
    // DOMContentLoaded handler than the _showResumeBanner() call.
    const reattach = coreSrc.indexOf('_discoverEmbedJobs();');
    const bannerCall = coreSrc.indexOf('_showResumeBanner();');
    check(reattach > 0 && bannerCall > 0 && reattach < bannerCall,
        'the embed re-attach precedes the resume banner on load',
        `reattach@${reattach}, banner@${bannerCall}`);
    check(/_finishEmbedPolling[\s\S]{0,2600}_showResumeBanner\(\)/.test(renameSrc),
        'and the banner is rebuilt when a job finishes (re-enables Resume)');

    console.log('\nwith a job live, Resume is offered but blocked');
    let r = run({ jobActive: true, queue: QUEUE });
    check(!!r.banner, 'the banner is still shown, not hidden',
        'hiding it would leave the queue invisible');
    const btn = find(r.banner, (n) => n.textContent === 'resume.btn_resume');
    check(btn && btn.disabled === true, 'Resume is disabled',
        `disabled=${btn && btn.disabled}`);
    check(!!find(r.banner, (n) => n.textContent === 'resume.waiting_for_job'),
        'and the banner says what it is waiting for');

    console.log('\nand clicking it anyway does nothing');
    btn.click();
    await new Promise((resolve) => setImmediate(resolve));
    check(r.state.renamed === null,
        'no second batch is started over the running one',
        `renamed=${JSON.stringify(r.state.renamed)}`);

    console.log('\nwith no job live, Resume behaves exactly as before');
    r = run({ jobActive: false, queue: QUEUE });
    const btn2 = find(r.banner, (n) => n.textContent === 'resume.btn_resume');
    check(btn2 && btn2.disabled === false, 'Resume is enabled',
        `disabled=${btn2 && btn2.disabled}`);
    btn2.click();
    await new Promise((resolve) => setImmediate(resolve));
    check(r.state.renamed && r.state.renamed.ops.length === 2,
        'clicking it resubmits the queued operations',
        `renamed=${r.state.renamed && r.state.renamed.ops.length} op(s)`);
    check(r.state.renamed && r.state.renamed.mode === 'embed',
        'carrying the stored embed mode');

    console.log('\nthe banner is rebuildable in place');
    r = run({ jobActive: true, queue: QUEUE });
    const first = r.banner;
    r.sandbox._showResumeBanner();          // e.g. called again when the job ends
    const after = Object.values(r.state.byId).filter((n) => n.id === 'resume-banner');
    check(after.length === 1, 'rebuilding leaves exactly one banner, not two',
        `${after.length} banner(s)`);
    check(r.body.children.filter((c) => c.id === 'resume-banner').length === 1,
        'and the old one is detached from the page');
    void first;

    console.log('\nDiscard still works while a job runs');
    r = run({ jobActive: true, queue: QUEUE });
    find(r.banner, (n) => n.textContent === 'resume.btn_discard').click();
    check(r.state.savedQueue && r.state.savedQueue.ops.length === 0,
        'the queue is cleared', `saved=${JSON.stringify(r.state.savedQueue)}`);

    console.log('\nno queue, no banner');
    r = run({ jobActive: false, queue: null });
    check(r.banner === null, 'nothing is drawn when there is nothing to resume');

    if (failures.length) {
        console.log(`\nFAILED (${failures.length}): the app can offer to re-run a `
            + `rename over files it is still writing.`);
        process.exit(1);
    }
    console.log('\nOK — Resume waits for the running job, and comes back when it ends.');
})().catch((e) => { console.error('ERROR:', e.message); process.exit(1); });
