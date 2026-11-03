#!/usr/bin/env node
/**
 * Regression guard for F2 — embed-status poll cadence must follow ACTIVITY,
 * not a stopwatch.
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/embed-poll-cadence-check.js
 *
 * Requires a running AMM server, a Chrome/Chromium binary and puppeteer-core:
 *   npm ci
 *
 * Why this file exists
 * --------------------
 * `_pollEmbedStatus` degraded from a 1 s poll to a 30 s poll on
 * `polls >= EMBED_POLL_FAST_LIMIT` — a pure elapsed-tick counter. A batch that
 * was remuxing perfectly well therefore had its progress bars and counter
 * repainted twice a minute from the ten-minute mark onward, which is exactly
 * when a long job most needs to look alive. The window now counts CONSECUTIVE
 * UNCHANGED payloads, so only a genuinely stalled job slows down.
 *
 * The test drives the real poller with `fetch` stubbed and the (deliberately
 * `let`) pacing constants shrunk, so a 600-poll window is exercised in seconds
 * rather than ten minutes. Real timers, real code path.
 */

const URL = process.env.AMM_URL || 'http://127.0.0.1:8000';
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';

const EXIT_SKIPPED = 77;

let puppeteer;
try {
    puppeteer = require('puppeteer-core');
} catch {
    console.error('SKIP: puppeteer-core is not installed. Run: npm ci');
    process.exit(EXIT_SKIPPED);
}

const failures = [];
const check = (ok, label, detail = '') => {
    console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? '  — ' + detail : ''}`);
    if (!ok) failures.push(label);
};

// Shrunk pacing: LIMIT 6 quiet polls, 20 ms fast, 300 ms slow. The ratio is
// what matters; the production values (600 / 1000 / 30000) are the same shape.
const FAST = 20, SLOW = 300, LIMIT = 6;

/**
 * Run the real _pollEmbedStatus against a scripted sequence of payloads and
 * return the observed gaps between successive fetches.
 *
 * mode: 'moving'   – progress advances on every poll (a healthy long batch)
 *       'frozen'   – identical payload every poll (a stalled job)
 *       'revive'   – frozen past the limit, then starts moving again
 */
async function drive(page, mode, pollCount) {
    return page.evaluate(async ({ mode, pollCount, FAST, SLOW, LIMIT }) => {
        EMBED_POLL_INTERVAL_MS = FAST;
        EMBED_POLL_SLOW_MS     = SLOW;
        EMBED_POLL_FAST_LIMIT  = LIMIT;

        const gaps = [];
        let n = 0, last = performance.now();
        const realFetch = window.fetch;

        const done = new Promise(resolve => {
            window.fetch = async (u) => {
                if (!String(u).includes('/api/embed-status/')) return realFetch(u);
                const now = performance.now();
                if (n > 0) gaps.push(Math.round(now - last));
                last = now;
                n++;
                // Freeze for the first (LIMIT + 3) polls in 'revive', forever in
                // 'frozen', never in 'moving'.
                const frozen = mode === 'frozen' || (mode === 'revive' && n <= LIMIT + 3);
                const progress = frozen ? 10 : 10 + n;
                const complete = n >= pollCount;
                if (complete) setTimeout(resolve, 0);
                return {
                    ok: true,
                    json: async () => ({
                        job_id: 'x'.repeat(32), total: 2, done: 0, complete,
                        warnings: [], status: complete ? 'complete' : 'running',
                        elapsed: n,          // ticks EVERY poll — must not count as activity
                        files: [{ name: 'big.mkv', status: 'embedding',
                                  detail: null, size: 999, progress }],
                    }),
                };
            };
        });

        _pollEmbedStatus('a'.repeat(32), 2);
        await done;
        window.fetch = realFetch;
        return gaps;
    }, { mode, pollCount, FAST, SLOW, LIMIT });
}

const median = a => { const s = [...a].sort((x, y) => x - y); return s[Math.floor(s.length / 2)]; };

(async () => {
    const browser = await puppeteer.launch({
        executablePath: CHROME,
        args: ['--no-sandbox', '--disable-dev-shm-usage'],
    });
    const page = await browser.newPage();
    page.on('dialog', d => d.dismiss());
    await page.goto(URL, { waitUntil: 'networkidle0' });
    await page.waitForFunction(() => typeof _pollEmbedStatus === 'function');

    // ── A busy job never slows down, however many polls it takes ──────────
    const moving = await drive(page, 'moving', LIMIT * 4);
    const movingMax = Math.max(...moving);
    check(movingMax < SLOW,
        `busy job stays fast for ${moving.length + 1} polls (well past the ${LIMIT}-poll window)`,
        `max gap ${movingMax} ms, median ${median(moving)} ms (slow would be ${SLOW})`);

    // ── A stalled job does degrade — the throttle still exists ────────────
    const frozen = await drive(page, 'frozen', LIMIT * 3);
    const early = frozen.slice(0, LIMIT - 1);
    const late  = frozen.slice(LIMIT + 1);
    check(Math.max(...early) < SLOW,
        'stalled job stays fast inside the window',
        `max ${Math.max(...early)} ms`);
    check(late.length > 0 && median(late) >= SLOW * 0.8,
        'stalled job degrades to the slow poll after the window',
        `median of later gaps ${median(late)} ms (want ≈${SLOW})`);

    // ── ...and recovers the instant it moves again ────────────────────────
    const revive = await drive(page, 'revive', LIMIT * 3);
    const afterRevival = revive.slice(LIMIT + 4);
    check(afterRevival.length > 0 && Math.max(...afterRevival) < SLOW,
        'first change snaps the cadence back to fast',
        `max gap after revival ${Math.max(...afterRevival)} ms`);

    // ── `elapsed` alone must not count as activity ────────────────────────
    // (the frozen run above ticks `elapsed` on every poll; if that leaked into
    //  the signature the job would never have slowed down at all)
    check(median(late) >= SLOW * 0.8,
        'a ticking `elapsed` does not masquerade as progress');

    await browser.close();

    if (failures.length) {
        console.error(`\nFAIL — ${failures.length} check(s): ${failures.join(', ')}`);
        process.exit(1);
    }
    console.log('\nOK — cadence follows activity: fast while moving, slow only when stalled.');
})().catch(err => { console.error('ERROR: ' + err.message); process.exit(1); });
