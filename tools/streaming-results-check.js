#!/usr/bin/env node
/**
 * Regression guard: streamed scan and match results become visible rows while
 * the stream runs, and the reader's choices survive later events (F27).
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/streaming-results-check.js
 *
 * The SSE results used to be collected silently and shown only when the stream
 * ended. Here EventSource is replaced in the page by a stream the test feeds one
 * event at a time, and the session POSTs are answered in the page, so the real
 * scan and match code runs without touching any folder or provider.
 */

const URL = process.env.AMM_URL || 'http://127.0.0.1:8000';
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';
const EXIT_SKIPPED = 77;
const REDRAW_WAIT_MS = 700;       // longer than STREAM_RENDER_INTERVAL_MS
const LARGE_STREAM = 10000;
const VISIBLE_CAP = 300;          // SCAN_RENDER_CAP / MATCH_RENDER_CAP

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
const pause = (page, ms = REDRAW_WAIT_MS) => page.evaluate(wait => new Promise(r => setTimeout(r, wait)), ms);

/** Feed `count` scan results starting at `from` into the newest stream. */
const feedScan = (page, from, count, organized = false) => page.evaluate((start, n, isOrganized) => {
    const stream = window.__streams[window.__streams.length - 1];
    for (let i = start; i < start + n; i++) {
        stream.emit('result', { file: { path: `/root/f${i}.mp4`, filename: `f${i}.mp4`, already_organized: isOrganized } });
    }
}, from, count, organized);

const feedMatch = (page, indices) => page.evaluate(list => {
    const stream = window.__streams[window.__streams.length - 1];
    list.forEach(index => stream.emit('result', { index, match: {
        original: scannedFiles[index], match: { title: `T${index}`, performers: [], source: 'tpdb' },
        confidence: 90, alternatives: [{ title: `Alt${index}`, performers: [] }],
    } }));
}, indices);

async function startScan(page) {
    const streams = await page.evaluate(() => {
        const before = window.__streams.length;
        document.getElementById('scan-path').value = '/root';
        window.__scanRun = scanFolder();
        return before + 1;
    });
    await page.waitForFunction(count => window.__streams.length === count, {}, streams);
}

(async () => {
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    const page = await browser.newPage();
    await page.setViewport({ width: 1280, height: 900 });
    page.on('dialog', dialog => dialog.dismiss());
    await page.goto(URL, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => typeof scanFolder === 'function' && typeof matchFiles === 'function');
    await page.evaluate(() => _i18nReady);
    await page.evaluate(() => {
        window.__streams = [];
        window.EventSource = class {
            constructor(url) { this.url = url; this.listeners = {}; this.closed = false; window.__streams.push(this); }
            addEventListener(type, listener) { (this.listeners[type] = this.listeners[type] || []).push(listener); }
            close() { this.closed = true; }
            emit(type, data) { (this.listeners[type] || []).forEach(listener => listener({ data: JSON.stringify(data) })); }
        };
        const realFetch = window.fetch;
        window.fetch = (input, settings) => {
            const address = String(input);
            if (address.startsWith('/api/scan-session') || address.startsWith('/api/match-session')) {
                return Promise.resolve(new Response(JSON.stringify({ session_id: 'test' }),
                                                    { headers: { 'content-type': 'application/json' } }));
            }
            return realFetch(input, settings);
        };
    });

    // ── Scan: rows appear while it runs ─────────────────────────────────────
    await startScan(page);
    await page.evaluate(() => window.__streams.at(-1).emit('stage', { stage: 'listing' }));
    check(await page.evaluate(() => document.getElementById('status-text').textContent === t('status.scan_listing')),
          'the scan says it is listing folders');
    await feedScan(page, 0, 3);
    await pause(page);
    check(await page.evaluate(() => document.querySelectorAll('#new-file-list .sf-row').length) === 3,
          'the first scanned files are visible before the scan ends');
    check(await page.evaluate(() => btnMatch.disabled), 'Match waits for the scan');

    await page.click('.file-cb[data-index="1"]');
    await feedScan(page, 3, 3);
    await pause(page);
    const scanState = await page.evaluate(() => ({
        rows: document.querySelectorAll('#new-file-list .sf-row').length,
        unticked: !document.querySelector('.file-cb[data-index="1"]').checked,
        newTicked: [3, 4, 5].every(i => document.querySelector(`.file-cb[data-index="${i}"]`).checked),
        focus: document.activeElement.dataset.index,
    }));
    check(scanState.rows === 6 && scanState.unticked && scanState.newTicked,
          'a file unticked during the scan stays unticked as more arrive', JSON.stringify(scanState));
    check(scanState.focus === '1', 'the keyboard stays where it was', `focus on ${scanState.focus}`);

    await feedScan(page, 6, 1, true);
    await pause(page);
    await page.evaluate(() => { document.getElementById('organized-section').open = true; });
    await feedScan(page, 7, 400);
    await pause(page);
    const capped = await page.evaluate(() => ({
        rows: document.querySelectorAll('#new-file-list .sf-row').length,
        more: !!document.querySelector('#new-file-list .sf-showall'),
        organizedOpen: document.getElementById('organized-section').open,
    }));
    check(capped.rows === VISIBLE_CAP && capped.more, 'a long scan keeps its visible rows capped', JSON.stringify(capped));
    check(capped.organizedOpen, 'an opened "already organised" section stays open');
    await page.click('#new-file-list .sf-showall');
    await feedScan(page, 407, 10);
    await pause(page);
    check(await page.evaluate(() => document.querySelectorAll('#new-file-list .sf-row').length) === 416,
          '"Show all" stays expanded as more arrive');

    await page.evaluate(() => window.__streams.at(-1).emit('done', { scanned: 417, total: 417, stopped: false }));
    await page.evaluate(() => window.__scanRun);
    const finished = await page.evaluate(() => ({ total: scannedFiles.length, selected: selectedScannedIndices.size,
                                                   unticked: !selectedScannedIndices.has(1), match: btnMatch.disabled }));
    check(finished.total === 417 && finished.selected === 415 && finished.unticked && !finished.match,
          'the finished scan keeps every choice and enables Match', JSON.stringify(finished));

    await startScan(page);
    await feedScan(page, 0, 5);
    await page.evaluate(() => stopScan());
    await page.evaluate(() => window.__scanRun);
    check(await page.evaluate(() => scannedFiles.length === 5 && document.querySelectorAll('#new-file-list .sf-row').length === 5),
          'stopping keeps exactly the files received');

    await startScan(page);
    const started = Date.now();
    await feedScan(page, 0, LARGE_STREAM);
    await pause(page);
    const large = await page.evaluate(() => ({ rows: document.querySelectorAll('.sf-row').length, total: scannedFiles.length }));
    check(large.total === LARGE_STREAM && large.rows <= VISIBLE_CAP,
          `${LARGE_STREAM} streamed files keep the page to ${VISIBLE_CAP} rows`, `${large.rows} rows in ${Date.now() - started} ms`);
    await page.evaluate(() => stopScan());
    await page.evaluate(() => window.__scanRun);

    // ── Match: cards appear while it runs ───────────────────────────────────
    await page.evaluate(() => {
        scannedFiles = Array.from({ length: 6 }, (_, i) => ({ path: `/root/m${i}.mp4`, filename: `m${i}.mp4` }));
        selectedScannedIndices = new Set(scannedFiles.map((_, i) => i));
        window.__matchRun = matchFiles();
    });
    await page.waitForFunction(() => window.__streams.at(-1).url.includes('match-stream'));
    await feedMatch(page, [2, 0]);
    await pause(page);
    check(await page.evaluate(() => document.querySelectorAll('[id^="match-item-"]').length) === 2,
          'the first matches are visible before matching ends');

    await page.evaluate(() => {
        toggleMatchFile(0, false);                                   // the card showing input 2
        document.querySelector('#match-item-1 [data-alts-toggle]').click();
        matchedResults[1] = { ...matchedResults[1], match: { ...matchedResults[1].match, title: 'Edited' } };
    });
    await feedMatch(page, [1, 3]);
    await pause(page);
    const live = await page.evaluate(() => ({
        cards: document.querySelectorAll('[id^="match-item-"]').length,
        untickedKept: !selectedMatchIndices.has(0),
        alternativesOpen: !document.querySelector('#match-item-1 [data-alts]').hidden,
        renameWaits: btnRename.disabled,
    }));
    check(live.cards === 4 && live.untickedKept, 'a card unticked during matching stays unticked', JSON.stringify(live));
    check(live.alternativesOpen, 'open alternatives stay open as more arrive');
    check(live.renameWaits, 'Rename waits for matching');

    await feedMatch(page, [4, 5]);
    await page.evaluate(() => window.__streams.at(-1).emit('done', { matched: 6, total: 6 }));
    await page.evaluate(() => window.__matchRun);
    const settled = await page.evaluate(() => ({
        titles: matchedResults.map(r => r.match.title),
        selected: [...selectedMatchIndices].sort(),
        rename: btnRename.disabled,
    }));
    check(JSON.stringify(settled.titles) === JSON.stringify(['Edited', 'T1', 'T2', 'T3', 'T4', 'T5']),
          'the finished run is in scan order and keeps the edit', settled.titles.join(','));
    check(JSON.stringify(settled.selected) === JSON.stringify([0, 1, 3, 4, 5]) && !settled.rename,
          'the unticked match follows its card to its final place', JSON.stringify(settled));

    await page.evaluate(() => { window.__matchRun = matchFiles(); });
    await page.waitForFunction(() => window.__streams.at(-1).url.includes('match-stream') && !window.__streams.at(-1).closed);
    await feedMatch(page, [0, 1, 2]);
    await page.evaluate(() => cancelMatch());
    await page.evaluate(() => window.__matchRun);
    check(await page.evaluate(() => matchedResults.length === 3 && document.querySelectorAll('[id^="match-item-"]').length === 3),
          'cancelling keeps exactly the matches received, even ones not yet drawn');

    // ── The embed queue says how long a file has waited for space ───────────
    const waiting = await page.evaluate(() => ({
        shown: _eqBuildRow({ name: 'big.mkv', status: 'embedding', stage: 'waiting', stage_elapsed: 83 })
            .querySelector('.eq-stage').textContent,
        expected: t('embed.stage_waiting_for', { time: '1:23' }),
    }));
    check(waiting.shown === waiting.expected, 'a wait for staging space shows its time', waiting.shown);

    await browser.close();
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — streamed results show as they arrive and keep the reader\'s choices.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
