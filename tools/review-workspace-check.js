#!/usr/bin/env node
/**
 * Regression guard: a review survives a refresh, a second tab's save is shown as
 * a conflict, and a file changed since the save loses its decision (R03).
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/review-workspace-check.js
 *
 * Runs a real scan of throwaway files in the system temp folder through the
 * server under test (a native-mode server, as the check gate starts), so the
 * saved versions are real nanosecond file times that went through the page.
 * Matches are set by hand: no provider is contacted.
 */

const fs = require('fs');
const os = require('os');
const path = require('path');

const URL = process.env.AMM_URL || 'http://127.0.0.1:8000';
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';
const EXIT_SKIPPED = 77;
const FILES = 100;
const SAVE_TIMEOUT_MS = 15000;
const CHANGED = 7;
const IDLE_WATCH_MS = 4000;       // longer than one autosave tick
// Timed polling: a tab in the background draws no frames, so the default
// frame-based polling would never look again.
const WAIT = { timeout: SAVE_TIMEOUT_MS, polling: 200 };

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

async function openApp(page) {
    await page.goto(URL, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => typeof openReview === 'function' && typeof _reviewAutosave === 'function');
    await page.evaluate(() => _i18nReady);
}

/** Wait for an autosave that brings the workspace past `revision`. */
const savedPast = (page, revision) => page.waitForFunction(
    above => typeof _review !== 'undefined' && _review && _review.revision > above && !_reviewSaving,
    WAIT, revision);

const reviewOf = page => page.evaluate(() => ({
    id: _review && _review.id, revision: _review && _review.revision,
    titles: matchedResults.map(r => r.match && r.match.title),
    stale: matchedResults.filter(r => r.review_stale).map(r => r.original.filename),
    selected: [...selectedMatchIndices].sort((a, b) => a - b),
    conflict: _reviewConflict,
}));

(async () => {
    const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'amm-review-check-'));
    for (let i = 0; i < FILES; i++) fs.writeFileSync(path.join(folder, `scene${String(i).padStart(3, '0')}.mp4`), `video ${i}`);
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    try {
        const first = await browser.newPage();
        first.on('dialog', dialog => dialog.dismiss());
        await openApp(first);

        // A real scan, then one edited decision per file and a partial selection.
        await first.evaluate(async dir => {
            document.getElementById('scan-path').value = dir;
            await scanFolder();
            matchedResults = scannedFiles.map((file, i) => ({
                original: file, match: { title: `Edited ${i}`, performers: [`Performer ${i}`] },
                confidence: 95, alternatives: [] }));
            displayMatches(false);
            selectedMatchIndices = new Set(matchedResults.map((_, i) => i).filter(i => i % 3 !== 0));
            _updateMatchUI();
        }, folder);
        check(await first.evaluate(() => scannedFiles.length) === FILES, `the scan found ${FILES} files`);
        await savedPast(first, 0);
        const saved = await reviewOf(first);
        check(!!saved.id, 'the review is saved without being asked', saved.id);
        check(await first.evaluate(() => !document.getElementById('review-status').hidden), 'and says where it is saved');

        // Refresh: everything comes back through "Continue review".
        await openApp(first);
        check(await first.evaluate(() => matchedResults.length) === 0, 'a refresh starts from an empty page');
        await first.waitForFunction(() => !document.getElementById('btn-continue-review').hidden);
        await first.click('#btn-continue-review');
        await first.waitForFunction(() => document.querySelectorAll('#review-list .review-row').length > 0);
        await first.click('#review-list .review-row .btn-primary');
        await first.waitForFunction(() => matchedResults.length > 0);
        const restored = await reviewOf(first);
        check(restored.titles.every((title, i) => title === `Edited ${i}`) && restored.titles.length === FILES,
              `all ${FILES} edited decisions came back`);
        check(JSON.stringify(restored.selected) === JSON.stringify(saved.selected), 'and the selection with them');
        check(restored.stale.length === 0, 'unchanged files are not taken for changed ones', restored.stale.join(', '));
        await first.evaluate(wait => new Promise(resolve => setTimeout(resolve, wait)), IDLE_WATCH_MS);
        check((await reviewOf(first)).revision === restored.revision, 'just viewing a review saves nothing');

        // A second tab opens the same review; both change it; the later save is refused.
        // The edits below are written straight into the page's state, where a real one
        // goes through a click or a redraw; so they say that the review changed.
        const second = await browser.newPage();
        second.on('dialog', dialog => dialog.dismiss());
        await openApp(second);
        await second.evaluate(id => openReview(id), saved.id);
        await first.evaluate(() => { matchedResults[1].match = { ...matchedResults[1].match, title: 'First tab' }; markReviewChanged(); });
        await first.waitForFunction(() => _reviewSavedJson.includes('First tab'), WAIT);
        await second.evaluate(() => { matchedResults[2].match = { ...matchedResults[2].match, title: 'Second tab' }; markReviewChanged(); });
        await second.waitForFunction(() => _reviewConflict, WAIT);
        const conflictText = await second.evaluate(() => document.getElementById('review-status').textContent);
        check(conflictText.includes(await second.evaluate(() => t('review.conflict'))), 'the second tab is told about the conflict');
        await second.evaluate(() => [...document.querySelectorAll('#review-status button')][0].click());
        await second.waitForFunction(() => !_reviewConflict && matchedResults[1].match.title === 'First tab');
        check((await reviewOf(second)).titles[2] === 'Edited 2', "loading the other tab's version replaces this tab's change");

        await first.evaluate(() => { matchedResults[3].match = { ...matchedResults[3].match, title: 'First again' }; markReviewChanged(); });
        await first.waitForFunction(() => _reviewSavedJson.includes('First again'), WAIT);
        await second.evaluate(() => { matchedResults[4].match = { ...matchedResults[4].match, title: 'Second kept' }; markReviewChanged(); });
        await second.waitForFunction(() => _reviewConflict, WAIT);
        await second.evaluate(() => [...document.querySelectorAll('#review-status button')][1].click());
        await second.waitForFunction(() => !_reviewConflict && _reviewSavedJson.includes('Second kept'), WAIT);
        const sessions = await second.evaluate(async () => (await (await fetch('/api/review-sessions')).json()).sessions);
        // Other browser checks share this server and may save reviews of their own;
        // this check's reviews are the ones named after its folder.
        const copies = sessions.filter(s => s.name.startsWith(path.basename(folder)));
        const kept = await reviewOf(second);
        check(copies.length === 2 && kept.id !== saved.id && copies.some(s => s.id === saved.id),
              "keeping this tab's version saves it as a copy beside the other", copies.map(s => s.name).join(' | '));

        // A file replaced after the save loses its saved decision.
        const changedFile = path.join(folder, `scene${String(CHANGED).padStart(3, '0')}.mp4`);
        fs.writeFileSync(changedFile, 'replaced');
        await second.evaluate(id => openReview(id), saved.id);
        const reopened = await reviewOf(second);
        check(JSON.stringify(reopened.stale) === JSON.stringify([path.basename(changedFile)]),
              'a replaced file is flagged', reopened.stale.join(', '));
        check(reopened.titles[CHANGED] === null && !reopened.selected.includes(CHANGED),
              'and cannot inherit the saved decision');
        check(await second.evaluate(n => document.querySelector(`#match-item-${n}`).textContent.includes(t('review.stale_row')), CHANGED),
              'its card says why');
    } finally {
        await browser.close();
        fs.rmSync(folder, { recursive: true, force: true });
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — reviews are saved, restored, guarded against conflicts and stale files.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
