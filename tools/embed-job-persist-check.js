#!/usr/bin/env node
/**
 * Regression guard: a chunked rename records its embed job id IMMEDIATELY.
 *
 *   node tools/embed-job-persist-check.js
 *
 * Exit 0 = pass, 1 = fail. Pure logic: no browser, no server, no puppeteer —
 * the real _doRename is extracted from rename.js and run against stubs, so this
 * test cannot drift from the shipped implementation the way a copy would.
 *
 * Why this file exists
 * --------------------
 * Batches over LARGE_BATCH files are split into CHUNK_SIZE chunks and submitted
 * one at a time by the BROWSER. The server creates the embed job on chunk 1 and
 * starts embedding it right away (a BackgroundTask), so live work exists on disk
 * from that moment. But the job id was only written to localStorage inside
 * _pollEmbedStatus, which the loop does not call until every chunk has been
 * submitted.
 *
 * Reload at chunk 3 of 20 and that work kept running with nothing able to find
 * it: no banner, no queue panel, and — once /api/jobs/active existed — still
 * nothing, because the id lived solely in a closure that the reload destroyed.
 * The window is not small: it is the entire rename phase of a large batch.
 *
 * What is asserted
 * ----------------
 *   • the id is stored while chunks are STILL being submitted, not after;
 *   • it is stored with the id the server actually returned;
 *   • a later chunk returning a DIFFERENT id (the server starts a fresh job
 *     when the one it is handed is unknown or expired) replaces the stored
 *     value rather than leaving a dead id behind;
 *   • the small-batch path, which never chunks, still records its job.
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

/** Pull a top-level function out of the real source by brace matching. */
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

/**
 * Run the real _doRename over `opCount` operations.
 * `idsPerChunk` gives the embed_job_id each chunk's response carries.
 * Returns what localStorage held at each point of interest.
 */
function drive({ opCount, idsPerChunk }) {
    const store = new Map();
    const snapshots = [];      // storage state observed DURING the loop
    let chunkIndex = 0;

    const sandbox = {
        markReviewChanged() {},
        console,
        // --- the pieces of the real module under test ---
        CHUNK_SIZE: 10,
        LARGE_BATCH: 20,
        EMBED_JOB_KEY: 'amm_embed_job',
        EMBED_JOBS_REMEMBERED: 8,
        localStorage: {
            setItem: (k, v) => store.set(k, v),
            getItem: (k) => (store.has(k) ? store.get(k) : null),
            removeItem: (k) => store.delete(k),
        },
        // --- stubs for everything _doRename touches ---
        t: () => '',
        showStatus: () => {},
        displayRenameResults: () => {},
        _saveRenameQueue: () => {},
        _showUnmatchedPanel: () => {},
        _eqReset: () => {},
        setTimeout,
        matchedResults: [],
        selectedMatchIndices: new Set(),
        progressFill: { style: {} },
        btnRename: { disabled: false },
        // Each chunk resolves with the id for that chunk, and we snapshot the
        // storage the instant the chunk returns — i.e. mid-loop.
        _sendChunk: async (chunk) => {
            const id = idsPerChunk[chunkIndex++];
            const results = chunk.map((op) => ({
                success: true, old_path: op.old_path, new_path: op.old_path + '.out',
            }));
            return { results, embed_job_id: id };
        },
        // Stand in for the poller: record that it ran, but do not let it run.
        _pollEmbedStatus: (jobId, total) => {
            sandbox._polled = { jobId, total };
            // The real poller re-records; keep that behaviour so the test
            // reflects the shipped flow.
            sandbox._saveEmbedJob(jobId, total);
        },
        _polled: null,
        _newOperationId: () => 'stub-operation-id',
        _conflictPolicy: () => 'suffix',
        _finishResumedQueue() {},
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);

    // Snapshot hook: called after every chunk, from the patched _saveRenameQueue
    // the loop already invokes once per successful chunk.
    sandbox._saveRenameQueue = () => {
        snapshots.push({
            afterChunk: chunkIndex,
            stored: store.get('amm_embed_job') || null,
        });
    };

    vm.runInContext(
        [extract('_saveEmbedJob'), extract('_loadEmbedJobs'), extract('_writeEmbedJobs'), extract('_applyRenameResults'), extract('_doRename')].join('\n\n'),
        sandbox
    );

    const ops = Array.from({ length: opCount }, (_, i) => ({ old_path: `/m/f${i}.mp4` }));
    return sandbox._doRename(ops, 'move', 'embed').then(() => ({
        snapshots,
        finalStored: store.get('amm_embed_job') || null,
        polled: sandbox._polled,
    }));
}

(async () => {
    console.log('a chunked batch records its job while chunks are still going\n');

    // 47 operations → 5 chunks of 10 (the last is 7). Server returns one id.
    const JOB = 'a'.repeat(32);
    let r = await drive({ opCount: 47, idsPerChunk: Array(5).fill(JOB) });

    // _saveRenameQueue also fires once BEFORE the loop and once after it, so
    // index 0 is the pre-loop call. Key on the chunk counter instead.
    const afterFirst = r.snapshots.find((s) => s.afterChunk === 1);
    check(!!afterFirst && afterFirst.stored !== null,
        'the job is stored after chunk 1, with 4 chunks still to submit',
        `stored=${afterFirst && afterFirst.stored}`);
    if (afterFirst && afterFirst.stored) {
        let parsed = {};
        try { parsed = JSON.parse(afterFirst.stored); } catch {}
        check(parsed.jobId === JOB, 'it stores the id the server returned',
            `jobId=${parsed.jobId}`);
        check(Number.isFinite(parsed.total), 'it stores a total to seed the banner',
            `total=${parsed.total}`);
    }
    check(r.snapshots.some((s) => s.afterChunk === 5), 'all 5 chunks were submitted',
        `max afterChunk=${Math.max(...r.snapshots.map((s) => s.afterChunk))}`);
    check(r.polled && r.polled.jobId === JOB,
        'the poller still starts once the loop ends', `polled=${JSON.stringify(r.polled)}`);

    console.log('\na server that starts a FRESH job mid-batch is followed');
    // Chunk 1 returns job A; the id expires; chunk 3 comes back with job B.
    const A = 'a'.repeat(32), B = 'b'.repeat(32);
    r = await drive({ opCount: 47, idsPerChunk: [A, A, B, B, B] });
    let finalId = {};
    try { finalId = JSON.parse(r.finalStored); } catch {}
    check(finalId.jobId === B,
        'the stored id follows the server to the new job',
        `stored=${finalId.jobId}`);
    check(finalId.jobId !== A,
        'the dead id is not left behind (it would strand the running job)');

    console.log('\nthe small-batch path still records its job');
    // 5 operations → single request, no chunking; _applyRenameResults polls.
    r = await drive({ opCount: 5, idsPerChunk: [A] });
    let smallId = {};
    try { smallId = JSON.parse(r.finalStored); } catch {}
    check(smallId.jobId === A, 'a non-chunked batch is recorded too',
        `stored=${smallId.jobId}`);

    if (failures.length) {
        console.log(`\nFAILED (${failures.length}): a reload mid-batch would leave a `
            + `running embed job that nothing can find — no banner, no queue panel, `
            + `and /api/jobs/active unable to help because the id was never written.`);
        process.exit(1);
    }
    console.log('\nOK — the embed job is findable from the moment the server starts it.');
})().catch((e) => { console.error('ERROR:', e.message); process.exit(1); });
