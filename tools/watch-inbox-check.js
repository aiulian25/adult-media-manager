#!/usr/bin/env node
/**
 * Regression guard: the inbox badge, its review hand-off and Settings → Watched
 * folders do what they say (R02).
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/watch-inbox-check.js
 *
 * The watch API is answered in the page (its own behaviour, including the
 * stability window, is covered by tests/test_watch_ingestion.py), and the scan
 * the inbox starts is recorded instead of run.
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

const ROOTS = [
    { path: '/media/downloads', paused: false, status: 'watching', checked_at: 1, inbox: 2 },
    { path: '/mnt/nas/incoming', paused: false, status: 'unavailable', checked_at: 1, inbox: 1 },
];
const INBOX = [
    { path: '/media/downloads/one.mp4', root: '/media/downloads', size: 1, admitted_at: 1 },
    { path: '/media/downloads/two.mkv', root: '/media/downloads', size: 1, admitted_at: 2 },
    { path: '/mnt/nas/incoming/a, b.mp4', root: '/mnt/nas/incoming', size: 1, admitted_at: 3 },
];

(async () => {
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    const page = await browser.newPage();
    page.on('dialog', dialog => dialog.dismiss());
    await page.goto(URL, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => typeof reviewInbox === 'function' && typeof refreshWatch === 'function');
    await page.evaluate(() => _i18nReady);

    await page.evaluate((roots, inbox) => {
        window.__watch = { roots, inbox, requests: [], scans: [] };
        const answer = (body, status = 200) => Promise.resolve(new Response(JSON.stringify(body),
            { status, headers: { 'content-type': 'application/json' } }));
        const realFetch = window.fetch;
        window.fetch = (input, settings) => {
            const address = String(input);
            if (!address.startsWith('/api/watch')) return realFetch(input, settings);
            const body = settings && settings.body ? JSON.parse(settings.body) : null;
            window.__watch.requests.push({ address, body });
            const state = () => ({ roots: window.__watch.roots, inbox: window.__watch.roots.reduce((n, r) => n + r.inbox, 0) });
            if (address === '/api/watch/inbox') return answer({ items: window.__watch.inbox });
            if (address === '/api/watch/inbox/claim') return answer({ claimed: body.paths.length });
            if (address === '/api/watch/roots' && body.path === '/etc') {
                return answer({ detail: 'Path not in an allowed media directory' }, 403);
            }
            return answer(state());
        };
        window.scanFolder = async () => { window.__watch.scans.push(scanPath.value); };
    }, ROOTS, INBOX);

    await page.evaluate(() => refreshWatch());
    const badge = await page.evaluate(() => ({ hidden: document.getElementById('btn-inbox').hidden,
                                               count: document.getElementById('inbox-count').textContent }));
    check(!badge.hidden && badge.count === '3', 'the inbox count shows beside Scan', JSON.stringify(badge));

    await page.click('#btn-inbox');
    await page.waitForFunction(() => window.__watch.scans.length === 1);
    const review = await page.evaluate(() => ({
        scanned: window.__watch.scans[0],
        claimed: window.__watch.requests.find(r => r.address === '/api/watch/inbox/claim').body.paths,
        toast: document.getElementById('toast-container').textContent,
        expected: t('inbox.skipped_comma', { n: 1 }),
    }));
    check(review.scanned === '/media/downloads/one.mp4,/media/downloads/two.mkv',
          'reviewing the inbox scans its files', review.scanned);
    check(JSON.stringify(review.claimed) === JSON.stringify(['/media/downloads/one.mp4', '/media/downloads/two.mkv']),
          'and takes exactly those out of the inbox');
    check(review.toast.includes(review.expected), 'a path the scan cannot take is said to stay behind');

    const rows = await page.evaluate(() => [...document.querySelectorAll('#watch-list .watch-row')].map(row => ({
        path: row.querySelector('.watch-path').textContent,
        status: row.querySelector('.watch-status').textContent,
        unavailable: row.querySelector('.watch-status').classList.contains('is-unavailable'),
    })));
    const unavailableText = await page.evaluate(() => t('watch.status_unavailable'));
    check(rows.length === 2 && rows[1].unavailable && rows[1].status.startsWith(unavailableText),
          'Settings lists each folder with its state', JSON.stringify(rows));

    await page.evaluate(() => document.querySelector('#watch-list .watch-row .glass-btn').click());
    await page.waitForFunction(() => window.__watch.requests.some(r => r.address === '/api/watch/roots/pause'));
    check(await page.evaluate(() => JSON.stringify(window.__watch.requests.find(r => r.address === '/api/watch/roots/pause').body))
          === JSON.stringify({ path: '/media/downloads', paused: true }), 'Pause asks the server to pause that folder');

    await page.evaluate(() => [...document.querySelectorAll('#watch-list .watch-row')][1].querySelectorAll('.glass-btn')[1].click());
    check(await page.evaluate(() => !document.getElementById('confirm-modal').classList.contains('hidden')),
          'stopping a watch asks first');
    await page.click('#confirm-modal-ok');
    await page.waitForFunction(() => window.__watch.requests.some(r => r.address === '/api/watch/roots/remove'));
    check(await page.evaluate(() => window.__watch.requests.find(r => r.address === '/api/watch/roots/remove').body.path)
          === '/mnt/nas/incoming', 'and then removes that folder only');

    await page.evaluate(() => {
        document.getElementById('settings-modal').classList.remove('hidden');
        document.getElementById('watch-path').value = '/etc';
    });
    await page.click('#watch-add');
    await page.waitForFunction(() => document.getElementById('watch-error').textContent !== '');
    check(await page.evaluate(() => document.getElementById('watch-error').textContent) === 'Path not in an allowed media directory',
          "a refused folder says why");
    check(await page.evaluate(() => document.getElementById('watch-path').getAttribute('aria-describedby')) === 'watch-error',
          'and the message belongs to the field');

    await page.evaluate(() => { window.__watch.roots = []; });
    await page.evaluate(() => refreshWatch());
    check(await page.evaluate(() => document.getElementById('btn-inbox').hidden), 'an empty inbox hides the button');

    await browser.close();
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — the inbox and watched folders work from the page.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
