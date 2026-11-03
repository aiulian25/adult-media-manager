#!/usr/bin/env node
/**
 * Regression guard: the editor's "Sources and changes" records per-field
 * choices and locks, shows them again, and match cards say where fields came
 * from (R05).
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/field-merge-check.js
 *
 * A throwaway file in the system temp folder is scanned and saved for real
 * (NFO only, no rename) through the server under test, which must run in
 * native mode as the check gate starts it. Provider lookups are answered in the
 * page. The server-side merge of a later match is covered by
 * tests/test_metadata_merge.py, which needs no provider either.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');

const URL = process.env.AMM_URL || 'http://127.0.0.1:8000';
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';
const EXIT_SKIPPED = 77;
const WAIT = { timeout: 15000, polling: 100 };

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

const TPDB = { id: 't-9', source: 'tpdb', title: 'the wrong title', release_date: '2021-03-14', site: 'Studio',
               performers: ['Bea', 'Ann', 'Cid'], tags: ['b'], description: 'TPDB text' };
const STASH = { id: 's-1', source: 'stashdb', title: 'The Right Title', release_date: '2021-01-01', site: 'Studio',
                performers: ['Ann', 'Bea'], tags: ['a'], description: 'Stash text' };

const pick = (page, field, source) => page.evaluate((f, s) =>
    document.querySelector(`#manual-sources-body input[name="merge-${f}"][value="${s}"]`).click(), field, source);
const lock = (page, field) => page.evaluate(f =>
    document.querySelector(`#manual-sources-body input[name="merge-${f}"]`).closest('.merge-row')
        .querySelector('.merge-lock input').click(), field);

(async () => {
    const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'amm-merge-check-'));
    fs.writeFileSync(path.join(folder, 'clip.mp4'), Buffer.alloc(256 * 1024, 7));
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    try {
        const page = await browser.newPage();
        page.on('dialog', dialog => dialog.dismiss());
        await page.goto(URL, { waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => typeof openManualEditModal === 'function' && typeof _renderManualSources === 'function');
        await page.evaluate(() => _i18nReady);
        await page.evaluate(async (dir, stash) => {
            const realFetch = window.fetch;
            window.__stash = stash;
            window.fetch = (input, settings) => String(input) === '/api/stashdb/scene'
                ? Promise.resolve(new Response(JSON.stringify({ scene: window.__stash }), { headers: { 'content-type': 'application/json' } }))
                : realFetch(input, settings);
            document.getElementById('scan-path').value = dir;
            await scanFolder();
            document.getElementById('embed-mode').value = 'nfo_only';
        }, folder, STASH);
        const file = await page.evaluate(() => scannedFiles[0]);

        // Opened from a TPDB match; StashDB fetched beside it.
        await page.evaluate((f, scene) => openManualEditModal(f, scene), file, TPDB);
        await page.waitForFunction(() => _manualChoices !== null, WAIT);
        check(await page.evaluate(() => !document.getElementById('manual-sources').open), 'the drawer starts closed, so the editor looks as before');
        await page.evaluate(() => {
            document.getElementById('manual-stashdb-url').value = 'https://stashdb.org/scenes/s-1';
            return fetchStashDBScene();
        });
        await page.evaluate(() => { document.getElementById('manual-sources').open = true; });
        await page.waitForFunction(() => document.querySelectorAll('#manual-sources-body .merge-row').length === 6, WAIT);
        const titleRow = await page.evaluate(() => document.querySelector('input[name="merge-title"]').closest('.merge-row').textContent);
        check(titleRow.includes('The Right Title') && titleRow.includes('the wrong title') &&
              await page.evaluate(() => document.querySelector('input[name="merge-title"]').closest('.merge-row').classList.contains('differs')),
              'both providers are compared field by field', titleRow);

        await pick(page, 'title', 'stashdb');
        await pick(page, 'release_date', 'tpdb');
        check(await page.evaluate(() => document.getElementById('manual-date').value) === TPDB.release_date,
              "choosing TPDB's date puts it in the form");
        await pick(page, 'performers', 'stashdb');
        await lock(page, 'performers');
        await page.evaluate(() => { document.getElementById('manual-rename-template').checked = false; });
        await page.evaluate(() => saveManualMetadata());

        const stored = await page.evaluate(async hash => (await (await fetch(`/api/field-choices/${hash}`)).json()), file.oshash);
        const summary = Object.fromEntries(Object.entries(stored.choices).map(([f, c]) => [f, `${c.source}${c.locked ? ' locked' : ''}`]));
        check(JSON.stringify(summary) === JSON.stringify({ title: 'stashdb', release_date: 'tpdb', performers: 'stashdb locked' }),
              'the save records each choice and the lock', JSON.stringify(summary));
        const nfo = fs.readFileSync(path.join(folder, 'clip.nfo'), 'utf8');
        check(nfo.includes('The Right Title') && nfo.includes(TPDB.release_date) && !nfo.includes('<name>Cid</name>'),
              'and the NFO holds exactly the chosen values');

        // Reopened later: the choices come back, and a fresh StashDB fetch leaves the locked performers alone.
        await page.evaluate((f, scene) => openManualEditModal(f, scene), file, TPDB);
        await page.waitForFunction(() => _manualChoices !== null && Object.keys(_manualChoices).length === 3, WAIT);
        await page.evaluate(() => { window.__stash = { ...window.__stash, performers: ['Zed'], title: 'Renamed At StashDB' }; });
        await page.evaluate(() => { document.getElementById('manual-stashdb-url').value = 'https://stashdb.org/scenes/s-1'; return fetchStashDBScene(); });
        await page.evaluate(() => { document.getElementById('manual-sources').open = true; _renderManualSources(); });
        const reopened = await page.evaluate(() => ({
            performers: [...manualPerformers],
            lockShown: document.querySelector('input[name="merge-performers"]').closest('.merge-row').querySelector('.merge-lock input').checked,
            history: document.querySelector('input[name="merge-release_date"]').closest('.merge-row').querySelector('.merge-history')?.textContent || '',
        }));
        check(JSON.stringify(reopened.performers) === JSON.stringify(STASH.performers), 'a later fetch does not overwrite locked performers',
              reopened.performers.join(', '));
        check(reopened.lockShown, 'the lock is shown again');
        check(reopened.history.includes(TPDB.release_date), 'the change history is shown', reopened.history);
        await page.evaluate(() => closeManualEditor());

        // A card merged by the server names its sources; an alternative keeps the locked field.
        await page.evaluate((f, tpdb) => {
            matchedResults = [{ original: f, confidence: 90,
                match: { ...tpdb, title: 'The Right Title', performers: ['Ann', 'Bea'] },
                alternatives: [{ ...tpdb, id: 't-10', title: 'Other', performers: ['Zed'] }],
                field_sources: {
                    title: { source: 'stashdb', locked: false, offered: tpdb.title, value: 'The Right Title' },
                    performers: { source: 'stashdb', locked: true, offered: tpdb.performers, value: ['Ann', 'Bea'] } } }];
            displayMatches(false);
        }, file, TPDB);
        const badge = await page.evaluate(() => [...document.querySelectorAll('#match-item-0 [data-badge] span')]
            .map(span => span.getAttribute('title')).find(text => text && text.startsWith(t('merge.badge'))) || '');
        check(badge.includes(`${await page.evaluate(() => t('merge.field_title'))}: StashDB`) && badge.includes(TPDB.title),
              'the card says which source each field came from, and what the match offered', badge);
        await page.evaluate(() => { window.fetch = () => new Promise(() => {}); useAlternative(0, 0); });
        const swapped = await page.evaluate(() => matchedResults[0].match);
        check(swapped.title === 'Other' && JSON.stringify(swapped.performers) === JSON.stringify(['Ann', 'Bea']),
              'choosing an alternative keeps the locked performers', JSON.stringify(swapped));
    } finally {
        await browser.close();
        fs.rmSync(folder, { recursive: true, force: true });
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — per-field choices and locks are recorded, shown and kept.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
