#!/usr/bin/env node
/**
 * Regression guard: a failed provider lookup can be retried on its own, and the
 * retry changes only the rows it asked about (R18).
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/provider-retry-check.js
 *
 * The match session, its result stream and the provider status are answered in
 * the page, so no provider is contacted and no file exists. The review it saves
 * and the provider limit it changes are removed and put back before it ends.
 */

const URL = process.env.AMM_URL || 'http://127.0.0.1:8000';
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';
const EXIT_SKIPPED = 77;
const WAIT = { timeout: 10000, polling: 50 };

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

const original = i => ({ path: `/synthetic/Scene ${i}.mp4`, filename: `Scene ${i}.mp4`, size: 1024 });
const found = i => ({ original: original(i), match: { id: `s-${i}`, source: 'stashdb', title: `Found ${i}` },
                      confidence: 90, alternatives: [] });
const failed = (i, kind) => ({ original: original(i), match: null, confidence: 0, alternatives: [], lookup_error: kind });
const stream = results => results.map((match, index) =>
    `event: result\ndata: ${JSON.stringify({ index, match })}\n\n`).join('')
    + `event: done\ndata: ${JSON.stringify({ matched: results.filter(r => r.match).length })}\n\n`;

(async () => {
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    try {
        const page = await browser.newPage();
        const sessions = [];
        let answer = [];
        let status = { stashdb: { state: 'waiting', wait_seconds: 12 }, tpdb: { state: 'ready', wait_seconds: 0 } };
        await page.setRequestInterception(true);
        page.on('request', request => {
            const url = request.url();
            if (url.endsWith('/api/match-session')) {
                sessions.push(JSON.parse(request.postData()).files.map(file => file.filename));
                return request.respond({ status: 200, contentType: 'application/json', body: '{"session_id":"s"}' });
            }
            if (url.includes('/api/match-stream')) {
                return request.respond({ status: 200, contentType: 'text/event-stream', body: stream(answer) });
            }
            if (url.endsWith('/api/provider-status')) {
                return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify(status) });
            }
            return request.continue();
        });
        await page.goto(URL, { waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => typeof retryFailedLookups === 'function' && typeof displayMatches === 'function');
        await page.evaluate(() => _i18nReady);
        await page.evaluate(rows => {
            document.getElementById('datasource').value = 'stashdb';
            matchedResults = rows;
            matchedResults[0].match.title = 'Edited by hand';
            displayMatches(true);
            toggleMatchFile(0, false);       // a choice the retry must not undo
        }, [found(0), failed(1, 'rate_limit'), failed(2, 'network')]);

        const header = await page.evaluate(() => document.getElementById('retry-failed-btn')?.textContent || '');
        check(header.includes(await page.evaluate(() => t('match.retry_failed', { n: 2 }))), 'the header offers to retry the 2 failed lookups', header);
        check(await page.evaluate(() => document.querySelector('#match-item-1 [data-nomatch]').textContent.includes(t('match.lookup_error_rate_limit'))),
              'a failed row says why it failed');
        check(await page.evaluate(() => !!document.querySelector('#match-item-1 [data-retry]') && !document.querySelector('#match-item-0 [data-retry]')),
              'only failed rows carry a Retry button');

        answer = [found(1), failed(2, 'network')];
        await page.click('#retry-failed-btn');
        await page.waitForFunction(() => !_matchInProgress && matchedResults[1].match, WAIT);
        check(JSON.stringify(sessions[0]) === JSON.stringify(['Scene 1.mp4', 'Scene 2.mp4']), 'the retry asks only for the failed files', sessions[0].join(', '));
        const after = await page.evaluate(() => ({
            first: matchedResults[0].match.title, firstSelected: selectedMatchIndices.has(0),
            second: matchedResults[1].match && matchedResults[1].match.title, secondSelected: selectedMatchIndices.has(1),
            third: matchedResults[2].lookup_error, rows: matchedResults.length,
            header: document.getElementById('retry-failed-btn')?.textContent || '',
            status: document.getElementById('status-text')?.textContent || document.getElementById('status-bar').textContent,
        }));
        check(after.first === 'Edited by hand' && !after.firstSelected && after.rows === 3, 'rows already matched keep their edits and selection');
        check(after.second === 'Found 1' && after.secondSelected, 'a retried file that now matches takes its place, selected');
        check(after.third === 'network' && after.header.includes(await page.evaluate(() => t('match.retry_failed', { n: 1 }))),
              'one still failing stays retryable');
        check(after.status.includes(await page.evaluate(() => t('match.retried', { fixed: 1, total: 2, left: 1 }))), 'the outcome is reported', after.status);

        check(await page.evaluate(() => !document.getElementById('provider-status').hidden
              && document.getElementById('provider-status').textContent === t('provider.waiting', { seconds: 12 })),
              'the source picker shows the provider is pausing');
        status = { stashdb: { state: 'ready', wait_seconds: 0 }, tpdb: { state: 'key_rejected', wait_seconds: 0 } };
        await page.select('#datasource', 'tpdb');
        await page.waitForFunction(() => document.getElementById('provider-status').textContent === t('provider.key_rejected'), WAIT);
        check(true, 'and names a rejected key for the source chosen');
        await page.select('#datasource', 'stashdb');
        await page.waitForFunction(() => document.getElementById('provider-status').hidden, WAIT);
        check(true, 'and hides itself when the provider is ready');

        answer = [found(2)];
        await page.click('#match-item-2 [data-retry]');
        await page.waitForFunction(() => !_matchInProgress && matchedResults[2].match, WAIT);
        check(JSON.stringify(sessions[1]) === JSON.stringify(['Scene 2.mp4']), 'a row\'s own Retry asks for that file alone');
        check(await page.evaluate(() => !document.getElementById('retry-failed-btn')), 'with nothing left to retry, the button goes');

        // ── A failure is still retryable after a reload: the review is saved as it changes ──
        await page.evaluate(row => { matchedResults = [row]; selectedMatchIndices = new Set(); displayMatches(false); },
                            failed(5, 'rejected'));
        await page.waitForFunction(() => _review && _reviewSavedJson.includes('"lookup_error":"rejected"'), { timeout: 15000, polling: 200 });
        const reviewId = await page.evaluate(() => _review.id);
        await page.reload({ waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => typeof openReview === 'function', WAIT);
        await page.evaluate(() => _i18nReady);
        await page.evaluate(id => openReview(id), reviewId);
        const reloaded = await page.evaluate(() => ({
            text: document.querySelector('#match-item-0 [data-nomatch]')?.textContent || '',
            retry: !!document.querySelector('#match-item-0 [data-retry]'),
            header: !!document.getElementById('retry-failed-btn'),
        }));
        check(reloaded.retry && reloaded.header, 'after a reload the failed lookup can still be retried');
        check(reloaded.text.includes(await page.evaluate(() => t('match.lookup_error_rejected'))),
              'a refused request says so, not "network error"', reloaded.text);

        // ── Each provider has its own limit in Settings ─────────────────────
        await page.evaluate(() => openSettingsModal());
        await page.waitForFunction(() => document.getElementById('settings-provider-concurrency-tpdb').value === '5', WAIT);
        await page.select('#settings-provider-concurrency-tpdb', '2');
        await page.evaluate(() => saveSettings());
        const limits = await page.evaluate(async () => (await (await fetch('/api/settings')).json()).provider_concurrency);
        check(limits.tpdb === 2 && limits.stashdb === 5, 'each provider keeps its own limit', JSON.stringify(limits));
        await page.evaluate(() => fetch('/api/settings', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                        body: JSON.stringify({ provider_concurrency: { tpdb: 5 } }) }));
        // The server under test is shared with other guards: leave no saved review behind.
        await page.evaluate(async id => {
            _reviewConflict = true;     // no autosave from here on
            await fetch(`/api/review-sessions/${encodeURIComponent(id)}`, { method: 'DELETE' });
        }, reviewId);
    } finally {
        await browser.close();
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — failed lookups are retried on their own, and nothing else is touched.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
