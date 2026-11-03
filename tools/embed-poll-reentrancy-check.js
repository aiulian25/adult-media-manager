#!/usr/bin/env node
/**
 * Regression guard: a second embed job must not orphan the first one's UI state.
 *
 *   node tools/embed-poll-reentrancy-check.js
 *
 * Exit 0 = pass, 1 = fail. Pure logic: no browser, no server, no puppeteer —
 * the real _pollEmbedStatus and _finishEmbedPolling are extracted from
 * rename.js and run against stubs, so this cannot drift from shipped code.
 *
 * Why this file exists
 * --------------------
 * Everything the embed progress UI uses is GLOBAL: one banner, one
 * document.title, one status bar, one #embed-queue-panel, one _eqLastJob, one
 * beforeunload flag, and one localStorage resume handle. _pollEmbedStatus had
 * no re-entrancy guard, so a second call simply started a second tick loop
 * against that same single set.
 *
 * The damage was not cosmetic. _finishEmbedPolling clears ALL of it, and it ran
 * for whichever job finished first — so a short manual save completing during a
 * long batch dismissed the batch's banner, released its unload guard, and
 * DELETED its localStorage handle. The batch kept running with nothing pointing
 * at it. Reachable today: start a rename, open a match card, Edit → Save.
 *
 * What is asserted
 * ----------------
 *   • re-attaching to the SAME job does not start a second loop;
 *   • a DIFFERENT job takes over, and the superseded loop stops polling;
 *   • the superseded loop finishing does NOT tear down the UI or delete the
 *     handle belonging to the job that replaced it — the bug above;
 *   • the owning loop finishing DOES clean up, so nothing leaks;
 *   • after cleanup a later job can claim ownership again.
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const RENAME = path.join(__dirname, '..', 'app', 'static', 'js', 'rename.js');
const src = fs.readFileSync(RENAME, 'utf8');

const failures = [];
function check(ok, label, detail) {
    console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? '  — ' + detail : ''}`);
    if (!ok) failures.push(label);
}

function extract(name) {
    const start = src.search(new RegExp(`(async )?function ${name}\\s*\\(`));
    if (start < 0) throw new Error(`${name} not found in rename.js`);
    let depth = 0;
    for (let j = src.indexOf('{', start); j < src.length; j++) {
        if (src[j] === '{') depth++;
        else if (src[j] === '}' && --depth === 0) return src.slice(start, j + 1);
    }
    throw new Error(`${name}: unbalanced braces`);
}

/** Let the microtask queue drain so awaited fetches settle. */
const settle = () => new Promise((r) => setImmediate(r));

function makeSandbox() {
    const store = new Map();
    const fetches = [];        // every job id polled, in order
    const pending = new Map(); // jobId -> resolve(payload) for the in-flight poll

    const sandbox = {
        console: { warn: () => {}, log: () => {}, error: console.error },
        setTimeout: () => 0,           // never let the loop reschedule itself
        document: { title: '' },
        EMBED_JOB_KEY: 'amm_embed_job',
        EMBED_JOBS_REMEMBERED: 8,
        EMBED_STATE_CONNECTED: 'connected',
        EMBED_STATE_DISCONNECTED: 'disconnected',
        EMBED_STATE_DISCOVERING: 'discovering',
        EMBED_STATUS_INVALID_ID: 400,
        EMBED_STATUS_NOT_FOUND: 404,
        _embedSyncState: 'discovering',
        _embedPollWake: null,
        EMBED_POLL_INTERVAL_MS: 1000,
        EMBED_POLL_SLOW_MS: 30000,
        EMBED_POLL_FAST_LIMIT: 600,
        // module-level state the extracted functions read and write
        _embedPollJobId: null,
        _embedPollGen: 0,
        _eqLastJob: null,
        _embedInProgress: false,
        bannerText: null,
        localStorage: {
            setItem: (k, v) => store.set(k, v),
            getItem: (k) => (store.has(k) ? store.get(k) : null),
            removeItem: (k) => store.delete(k),
        },
        // Hand back a promise we resolve by hand, so a poll can be left
        // in-flight while another job claims ownership — the exact race.
        fetch: (url) => {
            const id = url.split('/').pop();
            fetches.push(id);
            return new Promise((resolve) => {
                pending.set(id, (payload) =>
                    resolve({ ok: true, json: async () => payload }));
            });
        },
        t: () => '',
        showStatus: () => {},
        showToast: () => {},
        progressFill: { style: {} },
        statusBar: { classList: { add: () => {}, remove: () => {} } },
        _renderEmbedQueue: () => {},
        _showUnmatchedPanel: () => {},
        _embedProgressSig: (j) => `${j.done}/${j.total}`,
        resultsContainer: { appendChild: () => {} },
    };
    sandbox._setEmbedBanner = (txt) => {
        sandbox.bannerText = txt;
        sandbox._embedInProgress = true;
    };
    sandbox._clearEmbedBanner = () => {
        sandbox.bannerText = null;
        sandbox._embedInProgress = false;
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(
        [extract('_saveEmbedJob'), extract('_loadEmbedJobs'), extract('_writeEmbedJobs'),
         extract('_forgetEmbedJob'), extract('_embedRetryDelay'), extract('_pollEmbedStatus'),
         extract('_finishEmbedPolling')].join('\n\n'),
        sandbox
    );
    return { sandbox, store, fetches, pending };
}

const A = 'a'.repeat(32);
const B = 'b'.repeat(32);
const stored = (store) => {
    try { return JSON.parse(store.get('amm_embed_job')).jobId; } catch { return null; }
};

(async () => {
    console.log('re-attaching to the same job does not double up\n');
    let { sandbox, store, fetches } = makeSandbox();
    sandbox._pollEmbedStatus(A, 10);
    await settle();
    const afterFirst = fetches.length;
    sandbox._pollEmbedStatus(A, 10);   // e.g. the refresh re-attach in core.js
    await settle();
    check(fetches.length === afterFirst,
        'a second call for the SAME job starts no extra loop',
        `${fetches.length} poll(s), expected ${afterFirst}`);
    check(sandbox._embedPollGen === 1, 'and does not churn the generation',
        `gen=${sandbox._embedPollGen}`);

    console.log('\na different job takes over, and the old loop stops');
    ({ sandbox, store, fetches, pending } = makeSandbox());
    sandbox._pollEmbedStatus(A, 47);
    await settle();
    check(stored(store) === A, 'job A is stored while it owns the UI',
        `stored=${stored(store)}`);

    // B claims ownership while A's poll is still in flight.
    sandbox._pollEmbedStatus(B, 1);
    await settle();
    check(stored(store) === B, 'job B takes over the stored handle',
        `stored=${stored(store)}`);
    check(sandbox._embedPollGen === 2, 'ownership moved to a new generation',
        `gen=${sandbox._embedPollGen}`);

    console.log('\nthe superseded job finishing must not tear down the new one');
    const pollsBefore = fetches.length;
    // Now let A's in-flight poll resolve — and resolve it as COMPLETE, so the
    // old loop walks straight into _finishEmbedPolling. This is the bug.
    pending.get(A)({ job_id: A, done: 47, total: 47, complete: true,
                     warnings: [], status: 'complete', files: [] });
    await settle();
    await settle();

    check(stored(store) === B,
        "job A's completion does NOT delete job B's resume handle",
        `stored=${stored(store)}`);
    check(sandbox._embedInProgress === true,
        "and does NOT release the unload guard while B is still running");
    check(sandbox.bannerText !== null,
        "and does NOT dismiss B's banner");
    check(fetches.length === pollsBefore,
        'the superseded loop schedules no further polls',
        `${fetches.length} vs ${pollsBefore}`);

    console.log('\nthe owning job finishing does clean up');
    pending.get(B)({ job_id: B, done: 1, total: 1, complete: true,
                     warnings: [], status: 'complete', files: [] });
    await settle();
    await settle();
    check(stored(store) === A,
        'only the owner\'s handle is dropped; the superseded job has not been seen to end',
        `stored=${stored(store)}`);
    check(sandbox._embedInProgress === false, 'the unload guard is released');
    check(sandbox._embedPollJobId === null,
        'ownership is released so a later job can claim it',
        `owner=${sandbox._embedPollJobId}`);

    console.log('\nand a later job can then claim ownership');
    sandbox._pollEmbedStatus(A, 5);
    await settle();
    check(stored(store) === A, 'a new job after cleanup is tracked normally',
        `stored=${stored(store)}`);

    if (failures.length) {
        console.log(`\nFAILED (${failures.length}): a second embed job can still `
            + `dismiss the banner, release the unload guard, or delete the resume `
            + `handle of a job that is still writing files.`);
        process.exit(1);
    }
    console.log('\nOK — one job owns the progress UI at a time, and only it tears it down.');
})().catch((e) => { console.error('ERROR:', e.message); process.exit(1); });
