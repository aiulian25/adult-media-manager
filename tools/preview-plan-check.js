#!/usr/bin/env node
/**
 * Regression guard: what a preview shows is what the rename runs (F18).
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/preview-plan-check.js
 *
 * The toolbar and card previews send the performer limit and ignore a reply that
 * a newer request has overtaken. A batch keeps the conflict policy it was
 * previewed with for every chunk, and a resumed batch keeps the one it was saved
 * with — whatever the toolbar says by then. Every request is answered in the
 * page, so no file exists and nothing is renamed.
 */

const URL = process.env.AMM_URL || 'http://127.0.0.1:8000';
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';
const EXIT_SKIPPED = 77;
const WAIT = { timeout: 15000, polling: 50 };
const BATCH = 21;              // above LARGE_BATCH, so the rename runs in chunks
const SLOW_REPLY_MS = 600;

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
const json = body => ({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
const later = ms => new Promise(resolve => setTimeout(resolve, ms));

(async () => {
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    try {
        const page = await browser.newPage();
        const sent = { previewPaths: [], previewNames: [], renames: [] };
        let previewNameCalls = 0;
        let previewPathCalls = 0;
        await page.setRequestInterception(true);
        page.on('request', async request => {
            const url = request.url();
            const body = request.postData() ? JSON.parse(request.postData()) : null;
            if (url.endsWith('/api/preview-names')) {
                sent.previewNames.push(body);
                const call = ++previewNameCalls;
                if (call === 2) await later(SLOW_REPLY_MS);      // the older reply arrives last
                return request.respond(json({ names: body.operations.map(() => `${body.template}.mp4`),
                                              same: body.operations.map(() => false) }));
            }
            if (url.endsWith('/api/preview-paths')) {
                sent.previewPaths.push(body);
                const call = ++previewPathCalls;
                if (call === 2) await later(SLOW_REPLY_MS);
                const op = body.operations[0];
                return request.respond(json({ previews: body.operations.map(() => ({
                    old_path: op.old_path, new_path: `/synthetic/${op.template}.mp4`, same_as_source: false,
                    degenerate: false, unknown_vars: [] })) }));
            }
            if (url.endsWith('/api/rename')) {
                sent.renames.push(body);
                return request.respond(json({ results: body.operations.map(op => ({
                    success: true, old_path: op.old_path, new_path: `${op.old_path}.renamed`, action: body.action })),
                    embed_job_id: null }));
            }
            return request.continue();
        });
        await page.goto(URL, { waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => typeof renameFiles === 'function' && typeof displayMatches === 'function');
        await page.evaluate(() => _i18nReady);
        await page.evaluate(count => {
            matchedResults = Array.from({ length: count }, (_, i) => ({
                original: { path: `/synthetic/Scene ${i}.mp4`, filename: `Scene ${i}.mp4`, size: 1 },
                match: { id: `s-${i}`, source: 'stashdb', title: `Title ${i}`, performers: ['Ann', 'Bea', 'Cid'] },
                confidence: 90, alternatives: [] }));
            scannedFiles = matchedResults.map(r => r.original);
            document.getElementById('performer-limit').value = '2';
            displayMatches(true);
        }, BATCH);

        // ── Previews: the limit is sent, and an overtaken reply is ignored ──
        // displayMatches sent request 1 of each; let them settle first.
        await page.waitForFunction(() => document.querySelector('#match-item-0 [data-output-name]').textContent, WAIT);
        await later(SLOW_REPLY_MS);
        await page.evaluate(() => {
            template.value = 'older';
            _fetchNamePreviews();             // card request 2: slow
            updateTemplatePreview();          // toolbar request 2: slow
            template.value = 'newer';
            _fetchNamePreviews();             // card request 3: answered at once
            updateTemplatePreview();          // toolbar request 3: answered at once
        });
        await later(SLOW_REPLY_MS * 2);
        const shown = await page.evaluate(() => ({
            toolbar: document.getElementById('template-preview').textContent,
            card: document.querySelector('#match-item-0 [data-output-name]').textContent,
        }));
        check(sent.previewPaths.every(body => body.operations[0].performer_limit === 2),
              'the toolbar preview sends the performer limit', JSON.stringify(sent.previewPaths.map(b => b.operations[0].performer_limit)));
        check(sent.previewNames.every(body => body.performer_limit === 2), 'and so do the card previews');
        check(shown.toolbar.includes('newer') && !shown.toolbar.includes('older'),
              'a slow reply for an old template does not repaint the toolbar', shown.toolbar);
        check(shown.card === 'newer.mp4', 'nor the cards', shown.card);

        // ── A batch keeps the conflict policy it was previewed with ─────────
        await page.evaluate(() => {
            document.getElementById('conflict-policy').value = 'skip';
            document.getElementById('action').value = 'move';
            template.value = '{scene}';
            renameFiles();
        });
        await page.waitForFunction(() => !document.getElementById('preview-modal').classList.contains('hidden'), WAIT);
        const dryRun = sent.renames.find(body => body.action === 'test');
        check(dryRun && dryRun.on_conflict === 'skip', 'the dry run asks with the chosen conflict policy',
              dryRun && dryRun.on_conflict);
        await page.evaluate(() => { document.getElementById('conflict-policy').value = 'fail'; });
        await page.click('#preview-modal-confirm');
        const moved = () => sent.renames.filter(body => body.action === 'move')
            .reduce((total, body) => total + body.operations.length, 0);
        for (let waited = 0; moved() < BATCH && waited < WAIT.timeout; waited += WAIT.polling) await later(WAIT.polling);
        const chunks = sent.renames.filter(body => body.action === 'move');
        check(chunks.length > 1 && chunks.every(body => body.on_conflict === 'skip'),
              'every chunk runs with the previewed policy, though the toolbar changed meanwhile',
              chunks.map(body => body.on_conflict).join(','));

        // ── A resumed batch keeps the policy it was saved with ──────────────
        // The batch above clears its queue when it ends; wait, or it clears this one.
        await page.waitForFunction(() => localStorage.getItem(RENAME_QUEUE_KEY) === null && !btnRename.disabled, WAIT);
        sent.renames.length = 0;
        await page.evaluate(() => {
            // Its own operations: the batch above took its renamed rows out of the list.
            const remaining = [0, 1].map(i => ({ old_path: `/synthetic/Left ${i}.mp4`, scene_data: { title: `Left ${i}` },
                file_data: { path: `/synthetic/Left ${i}.mp4` }, template: '{scene}', flat: false, performer_limit: 2 }));
            _saveRenameQueue(remaining, 'move', 'embed', _newOperationId(), 'suffix');
            document.getElementById('conflict-policy').value = 'fail';
            _showResumeBanner();
        });
        await page.waitForFunction(() => document.querySelector('#resume-banner .btn-primary:not([disabled])'), WAIT);
        await page.click('#resume-banner .btn-primary');
        for (let waited = 0; !sent.renames.length && waited < WAIT.timeout; waited += WAIT.polling) await later(WAIT.polling);
        check(sent.renames.length > 0 && sent.renames.every(body => body.on_conflict === 'suffix'),
              'a resumed batch uses the policy it was saved with', sent.renames.map(body => body.on_conflict).join(','));
        await page.waitForFunction(() => !btnRename.disabled, WAIT);
        const afterResume = await page.evaluate(() => ({
            queue: localStorage.getItem(RENAME_QUEUE_KEY), banner: !!document.getElementById('resume-banner') }));
        check(afterResume.queue === null && !afterResume.banner,
              'once a small resumed batch has run, its queue and the Resume banner are gone', JSON.stringify(afterResume));

        // ── A different small rename leaves an interrupted batch resumable ──
        sent.renames.length = 0;
        const kept = await page.evaluate(async () => {
            const waiting = [{ old_path: '/synthetic/Waiting.mp4', scene_data: { title: 'Waiting' },
                               file_data: { path: '/synthetic/Waiting.mp4' }, template: '{scene}', flat: false }];
            _saveRenameQueue(waiting, 'move', 'embed', 'interrupted-batch', 'suffix');
            await _doRename([{ old_path: '/synthetic/Other.mp4', scene_data: { title: 'Other' },
                               file_data: { path: '/synthetic/Other.mp4' }, template: '{scene}', flat: false }],
                            'move', 'embed', 'another-batch', 'suffix');
            const queue = JSON.parse(localStorage.getItem(RENAME_QUEUE_KEY) || 'null');
            _saveRenameQueue([], 'move');
            return queue && queue.batchId;
        });
        check(sent.renames.length === 1 && kept === 'interrupted-batch',
              "a different small rename does not clear another batch's queue", String(kept));
    } finally {
        await browser.close();
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — previews show the plan the rename runs.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
