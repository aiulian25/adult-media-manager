#!/usr/bin/env node
/**
 * Regression guard: not being able to see a job must never read as it being over.
 *
 *   node tools/job-recovery-check.js
 *
 * No browser, no server: the real job lifecycle is extracted from rename.js and run
 * against a scripted server and hand-driven timers. Every non-2xx answer, or eight
 * network errors, used to end the poller and delete the job's handle, which then
 * offered Resume over work still writing files.
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(
    path.join(__dirname, '..', 'app', 'static', 'js', 'rename.js'), 'utf8');

function extract(name) {
    const start = source.search(new RegExp(`(async )?function ${name}\\s*\\(`));
    if (start < 0) throw new Error(`${name} not found`);
    let depth = 0;
    for (let index = source.indexOf('{', start); index < source.length; index++) {
        if (source[index] === '{') depth++;
        else if (source[index] === '}' && --depth === 0) return source.slice(start, index + 1);
    }
    throw new Error(`${name}: unbalanced braces`);
}

const LIFECYCLE = ['_saveEmbedJob', '_loadEmbedJobs', '_writeEmbedJobs', '_forgetEmbedJob',
    '_embedRetryDelay', '_fetchActiveJobs', '_discoverEmbedJobs', '_runEmbedDiscovery',
    '_embedRefresh', '_embedJobActive', '_pollEmbedStatus', '_finishEmbedPolling'];
const STATE = `
    let _embedPollJobId = null; let _embedPollGen = 0; let _embedPollWake = null;
    const EMBED_STATE_DISCOVERING='discovering', EMBED_STATE_CONNECTED='connected',
          EMBED_STATE_DISCONNECTED='disconnected', EMBED_STATE_TERMINAL='terminal';
    let _embedSyncState = EMBED_STATE_DISCOVERING;
    let _embedDiscovery = null; let _embedDiscoveryFails = 0; let _embedDiscoveryTimer = null;
    let _eqLastJob = null;
    const EMBED_JOB_KEY='amm_embed_job', EMBED_JOBS_REMEMBERED=8;
    const EMBED_POLL_INTERVAL_MS=1000, EMBED_POLL_SLOW_MS=30000, EMBED_POLL_FAST_LIMIT=600;
    const EMBED_STATUS_INVALID_ID=400, EMBED_STATUS_NOT_FOUND=404;
    function state() { return { owner: _embedPollJobId, sync: _embedSyncState, active: _embedJobActive() }; }
`;

const FETCH_LIMIT = 500;
const A = 'a'.repeat(32);
const B = 'b'.repeat(32);
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(r => setImmediate(r)); };
const json = (body, status = 200) => ({ ok: status < 400, status, json: async () => body });
const html = status => ({ ok: status < 400, status, json: async () => { throw new Error('not JSON'); } });
const running = (id, done = 1) => json({ job_id: id, total: 3, done, complete: false, warnings: [], status: 'running' });
const finished = (id, status = 'complete') => json({ job_id: id, total: 3, done: 3, complete: true, warnings: [], status });

function browser(server, seed = null) {
    const store = new Map(seed ? [['amm_embed_job', JSON.stringify(seed)]] : []);
    const timers = [];
    const log = { fetches: [], banners: [], toasts: [], resumeDraws: 0, resumeActive: [] };
    const sandbox = {
        console: { warn() {}, log() {}, error() {} },
        setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
        clearTimeout: (id) => { if (id && timers[id - 1]) timers[id - 1].fn = null; },
        document: { title: '' },
        localStorage: {
            setItem: (k, v) => store.set(k, v),
            getItem: k => (store.has(k) ? store.get(k) : null),
            removeItem: k => store.delete(k),
        },
        fetch: async (url) => {
            log.fetches.push(url);
            // A real request never answers in the same tick. Yielding here also
            // turns a regression that loops between jobs into a failure, not a hang.
            await new Promise(resolve => setImmediate(resolve));
            if (log.fetches.length > FETCH_LIMIT) throw new Error('runaway polling');
            const answer = await server(url);
            if (answer instanceof Error) throw answer;
            return answer;
        },
        t: (key) => key,
        showStatus() {}, showToast: (title) => log.toasts.push(title),
        progressFill: { style: {} }, statusBar: { classList: { add() {}, remove() {} } },
        _renderEmbedQueue() {}, _showUnmatchedPanel() {},
        _embedProgressSig: job => `${job.done}/${job.total}`,
        resultsContainer: { appendChild() {} },
        _setEmbedBanner: text => log.banners.push(text),
        _clearEmbedBanner: () => log.banners.push(null),
        _showResumeBanner: () => { log.resumeDraws++; log.resumeActive.push(sandbox.state().active); },
    };
    vm.createContext(sandbox);
    vm.runInContext(STATE + LIFECYCLE.map(extract).join('\n\n'), sandbox);
    return {
        sandbox, store, timers, log,
        stored: () => {
            const raw = store.get('amm_embed_job');
            if (!raw) return [];
            const value = JSON.parse(raw);
            return [value.jobId, ...(value.others || []).map(job => job.jobId)];
        },
        fire: async () => {
            const due = timers.splice(0).filter(timer => timer.fn);
            due.forEach(timer => timer.fn());
            await settle();
            return due.map(timer => timer.ms);
        },
    };
}

const failures = [];
const check = (ok, label, detail = '') => {
    console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? ` — ${detail}` : ''}`);
    if (!ok) failures.push(label);
};
const activeList = (...ids) => json({ jobs: ids.map(id => ({ job_id: id, total: 3, done: 1, complete: false })) });

async function uncertainAnswersKeepTheHandle() {
    console.log('an uncertain answer keeps the job');
    const answers = {
        'HTTP 500': html(500), 'HTTP 502': html(502), 'HTTP 401': json({}, 401), 'HTTP 403': json({}, 403),
        'a disconnect': new TypeError('Failed to fetch'), 'a proxy page with 200': html(200),
        'JSON that is not a job': json({ hello: 1 }),
    };
    for (const [name, answer] of Object.entries(answers)) {
        let broken = true;
        const page = browser(url => (url.includes('jobs/active') ? activeList(A)
            : broken ? answer : running(A)), { jobId: A, total: 3 });
        page.sandbox._discoverEmbedJobs();
        await settle();
        for (let i = 0; i < 12; i++) await page.fire();
        const during = page.sandbox.state();
        check(during.owner === A && page.stored().includes(A), `${name}: still watching after 12 tries`);
        check(during.sync === 'disconnected' && during.active, `${name}: reported as disconnected, Resume stays off`);
        check(page.log.banners.includes('embed.reconnecting'), `${name}: says it is reconnecting`);
        check(page.log.resumeActive.every(Boolean), `${name}: Resume was never offered`);
        broken = false;
        await page.fire();
        check(page.sandbox.state().sync === 'connected', `${name}: reconnects when the server answers`);
    }
}

async function retriesBackOff() {
    console.log('retries back off, and a refocus retries at once');
    const page = browser(url => (url.includes('jobs/active') ? activeList(A) : html(500)), { jobId: A, total: 3 });
    page.sandbox._discoverEmbedJobs();
    await settle();
    const delays = [];
    for (let i = 0; i < 8; i++) delays.push(...await page.fire());
    check(delays[0] === 2000 && delays[1] === 4000, 'delays grow', delays.join(','));
    check(Math.max(...delays) === 30000, 'and stop at the slow interval');
    const before = page.log.fetches.length;
    page.sandbox._embedRefresh();
    await settle();
    check(page.log.fetches.length === before + 1, 'a refocus polls immediately');
    page.sandbox._embedRefresh();
    await settle();
    check(page.timers.filter(timer => timer.fn).length === 1, 'without starting a second loop');
}

async function endsAreConfirmed() {
    console.log('only a confirmed end clears the handle');
    let page = browser(url => (url.includes('jobs/active') ? activeList()
        : finished(A)), { jobId: A, total: 3 });
    page.sandbox._discoverEmbedJobs();
    await settle();
    check(page.stored().length === 0 && page.sandbox.state().sync === 'terminal', 'a completed job clears, and nothing is active');
    check(page.log.resumeActive[page.log.resumeActive.length - 1] === false, 'then Resume is offered');

    page = browser(url => (url.includes('jobs/active') ? activeList() : finished(A, 'interrupted')), { jobId: A, total: 3 });
    page.sandbox._discoverEmbedJobs();
    await settle();
    check(page.log.toasts.includes('embed.interrupted_title'), 'an interrupted job says so');
    check(page.stored().length === 0, 'and clears');

    page = browser(url => (url.includes('jobs/active') ? activeList() : json({}, 404)), { jobId: A, total: 3 });
    page.sandbox._discoverEmbedJobs();
    await settle();
    check(page.stored().length === 0 && !page.sandbox.state().active, 'an expired job the server no longer lists clears');

    page = browser(url => (url.includes('jobs/active') ? activeList(A) : json({}, 404)), { jobId: A, total: 3 });
    page.sandbox._discoverEmbedJobs();
    await settle();
    check(page.stored().includes(A) && page.sandbox.state().active, 'a 404 for a job the server still lists does not');

    let listWorks = false;
    page = browser(url => {
        if (url.includes('jobs/active')) return listWorks ? activeList() : html(502);
        return json({}, 404);
    }, { jobId: A, total: 3 });
    page.sandbox._discoverEmbedJobs();
    await settle();
    await page.fire();
    check(page.stored().includes(A), 'a 404 is not believed while the list is unavailable');
    listWorks = true;
    await page.fire();
    check(page.stored().length === 0, 'and clears once the list confirms it');

    page = browser(url => (url.includes('jobs/active') ? activeList() : json({}, 400)), { jobId: 'bad', total: 3 });
    page.sandbox._discoverEmbedJobs();
    await settle();
    check(page.stored().length === 0, 'an id the server rejects clears');
}

async function discovery() {
    console.log('discovery');
    let page = browser(url => (url.includes('jobs/active') ? activeList(A) : running(A)));
    check(page.sandbox.state().active, 'before any answer, nothing counts as safe');
    page.sandbox._discoverEmbedJobs();
    await settle();
    check(page.sandbox.state().owner === A, 'a private tab with empty storage finds the running job');
    check(page.stored().includes(A), 'and keeps a handle to it');

    page = browser(url => (url.includes('jobs/active')
        ? json({ jobs: [{ job_id: A, total: 3, done: 3, complete: true }] }) : running(A)));
    page.sandbox._discoverEmbedJobs();
    await settle();
    check(page.sandbox.state().owner === null && !page.sandbox.state().active, 'a finished job alone is not attached to');

    let up = false;
    page = browser(url => (up ? activeList() : new TypeError('Failed to fetch')));
    page.sandbox._discoverEmbedJobs();
    await settle();
    check(page.sandbox.state().sync === 'disconnected' && page.sandbox.state().active, 'an unreachable server with no handles is uncertain, not idle');
    check(page.timers.some(timer => timer.fn), 'and is retried');
    up = true;
    await page.fire();
    check(page.sandbox.state().sync === 'terminal', 'then resolves when it answers');

    page = browser(url => activeList());
    const first = page.sandbox._discoverEmbedJobs();
    const second = page.sandbox._discoverEmbedJobs();
    check(first === second, 'simultaneous callers share one request');
    await settle();
    check(page.log.fetches.length === 1, 'one fetch');
}

async function twoJobs() {
    console.log('two jobs');
    const states = { [A]: running(A), [B]: running(B) };
    const listed = new Set([A, B]);
    const page = browser((url) => {
        if (url.includes('jobs/active')) return activeList(...listed);
        return states[url.split('/').pop()];
    });
    page.sandbox._pollEmbedStatus(A, 3);
    await settle();
    page.sandbox._pollEmbedStatus(B, 1);
    await settle();
    check(page.stored().join() === [B, A].join(), 'both handles are kept', page.stored().join());
    states[B] = finished(B);
    listed.delete(B);
    await page.fire();
    check(page.sandbox.state().owner === A, 'when B finishes, A is shown');
    check(page.stored().join() === A, 'and only B is forgotten');
    check(page.log.resumeActive.every(Boolean), 'Resume is not offered in between');
    states[A] = finished(A);
    listed.delete(A);
    await page.fire();
    check(page.stored().length === 0 && !page.sandbox.state().active, 'true completion finally clears everything');
}

async function storage() {
    console.log('storage');
    let page = browser(() => activeList(), { jobId: A, total: 7 });
    check(page.sandbox._loadEmbedJobs()[0].total === 7, 'the old single-job value still reads');
    page = browser(() => activeList());
    for (let i = 0; i < 20; i++) page.sandbox._saveEmbedJob(String(i).padStart(32, '0'), 1);
    check(page.stored().length === 8, 'the set is bounded', String(page.stored().length));
    check(page.stored()[0].endsWith('19'), 'keeping the newest');
    page.store.set('amm_embed_job', 'not json');
    check(page.sandbox._loadEmbedJobs().length === 0, 'corrupt storage reads as empty');
}

async function handleCarriesTheOlderJob() {
    console.log('the older job survives on its handle alone');
    const states = { [A]: running(A), [B]: running(B) };
    let listAvailable = true;
    const page = browser((url) => {
        if (url.includes('jobs/active')) return listAvailable ? activeList(A, B) : html(502);
        return states[url.split('/').pop()];
    });
    page.sandbox._pollEmbedStatus(A, 3);
    await settle();
    page.sandbox._pollEmbedStatus(B, 1);
    await settle();
    listAvailable = false;
    states[B] = finished(B);
    await page.fire();
    check(page.sandbox.state().owner === A, 'with the job list down, A is found from its handle');
    check(page.stored().join() === A, 'and A\'s handle is still there', page.stored().join());
}

(async () => {
    await uncertainAnswersKeepTheHandle();
    await retriesBackOff();
    await endsAreConfirmed();
    await discovery();
    await twoJobs();
    await handleCarriesTheOlderJob();
    await storage();
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — a job is only over when the server says so.');
})().catch((error) => { console.error('ERROR:', error.stack); process.exit(1); });
