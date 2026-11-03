#!/usr/bin/env node
/**
 * Regression guard: the Unmatched panel lists only files without a match, and
 * counts the matched files a rename left out.
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/unmatched-panel-check.js
 *
 * A file the manual editor matched and saved stays in the results as a matched
 * card; the panel drawn when its embed finished listed it as "unmatched — action
 * required" all the same. A file saved by hand is done, so it is not counted as
 * waiting for a rename either, nor picked again when the list redraws. The
 * sidecar-only modes are offered and kept by the picker too.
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

(async () => {
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    try {
        const page = await browser.newPage();
        await page.goto(URL, { waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => typeof _showUnmatchedPanel === 'function');
        await page.evaluate(() => _i18nReady);

        const panel = await page.evaluate(() => {
            const file = name => ({ path: `/synthetic/${name}.mp4`, filename: `${name}.mp4` });
            matchedResults = [
                { original: file('Saved by hand'), match: { title: 'Saved', manual_entry: true }, confidence: 100 },
                { original: file('Left out'), match: { title: 'Left out' }, confidence: 90 },
                { original: file('No match'), match: null, confidence: 0 },
            ];
            _showUnmatchedPanel();
            const shown = document.getElementById('unmatched-panel');
            return { names: [...shown.querySelectorAll('.um-name')].map(node => node.textContent),
                     unmatched: shown.querySelector('.um-count:not(.um-not-renamed)').textContent,
                     notRenamed: shown.querySelector('.um-not-renamed')?.textContent || '' };
        });
        check(panel.names.join() === 'No match.mp4', 'only the file without a match is listed', panel.names.join());
        check(panel.unmatched.includes('1'), 'and counted as unmatched', panel.unmatched);
        check(panel.notRenamed.includes('1'), 'the left-out matched file is counted as not renamed, the saved one is not',
              panel.notRenamed);

        const onlyLeftOut = await page.evaluate(() => {
            matchedResults[2].match = { title: 'Matched now', manual_entry: true };
            _showUnmatchedPanel();
            const shown = document.getElementById('unmatched-panel');
            return shown && { rows: shown.querySelectorAll('.um-row').length, title: !!shown.querySelector('.um-title'),
                              cta: !!shown.querySelector('.um-cta') };
        });
        check(onlyLeftOut && !onlyLeftOut.rows && !onlyLeftOut.title && onlyLeftOut.cta,
              'with nothing unmatched, the panel still leads back to the left-out files', JSON.stringify(onlyLeftOut));

        const gone = await page.evaluate(() => {
            matchedResults.splice(1, 1);
            _showUnmatchedPanel();
            return !document.getElementById('unmatched-panel');
        });
        check(gone, 'once nothing is unmatched or left out, the panel is gone');

        const picked = await page.evaluate(() => {
            const file = name => ({ path: `/synthetic/${name}.mp4`, filename: `${name}.mp4`, size: 1 });
            matchedResults = [
                { original: file('Saved by hand'), match: { title: 'Saved', manual_entry: true }, confidence: 100 },
                { original: file('Fresh match'), match: { title: 'Fresh' }, confidence: 100 },
            ];
            const names = () => [...selectedMatchIndices].sort().map(i => matchedResults[i].original.filename).join();
            displayMatches();
            const redrawn = names();
            selectHighConfidence();
            const high = names();
            toggleSelectAllMatches(true);
            return { redrawn, high, all: names() };
        });
        check(picked.redrawn === 'Fresh match.mp4', 'a redraw leaves the file saved by hand unticked', picked.redrawn);
        check(picked.high === 'Fresh match.mp4', 'and so does Select high-confidence', picked.high);
        check(picked.all === 'Saved by hand.mp4,Fresh match.mp4', 'Select all still means all', picked.all);

        const modes = await page.evaluate(() => ['nfo_without_poster', 'poster_only'].map(mode => {
            embedModeSel.value = mode;
            return _getEmbedMode();
        }));
        check(modes.join() === 'nfo_without_poster,poster_only', 'the picker offers and keeps NFO only and Poster only',
              modes.join());
    } finally {
        await browser.close();
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — the Unmatched panel lists unmatched files and counts the ones not renamed.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
