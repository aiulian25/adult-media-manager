#!/usr/bin/env node
/**
 * Regression guard: "Update metadata…" previews a before/after diff, applies
 * exactly that, and changes only the ticked fields of files it never moves (R08).
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/metadata-patch-check.js
 *
 * Throwaway files with NFOs in the system temp folder are scanned and patched
 * for real through the server under test (a native-mode server, as the check
 * gate starts). Matches are set by hand: no provider is contacted.
 */

const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawnSync } = require('child_process');

const URL = process.env.AMM_URL || 'http://127.0.0.1:8000';
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';
const EXIT_SKIPPED = 77;
const FILES = 3;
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
const fs_size = file => fs.statSync(file).size;
const hash = file => crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex');
const nfo = i => `<?xml version="1.0" encoding="UTF-8"?>
<movie>
  <title>Old ${i}</title>
  <premiered>2020-01-0${i + 1}</premiered>
  <studio>Studio</studio>
  <plot>Old plot</plot>
  <genre>Adult</genre>
  <tag>keep</tag>
  <actor><name>Ann</name></actor>
  <custom>other tool</custom>
</movie>
`;

(async () => {
    const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'amm-patch-check-'));
    const videos = [];
    for (let i = 0; i < FILES; i++) {
        const video = path.join(folder, `Studio - Scene ${i}.mp4`);
        fs.writeFileSync(video, crypto.randomBytes(64 * 1024));
        fs.writeFileSync(video.replace(/\.mp4$/, '.nfo'), nfo(i));
        videos.push(video);
    }
    const before = Object.fromEntries(videos.map(v => [v, hash(v)]));
    const names = fs.readdirSync(folder).sort();
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    try {
        const page = await browser.newPage();
        page.on('dialog', dialog => dialog.dismiss());
        await page.goto(URL, { waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => typeof openPatchModal === 'function' && typeof scanFolder === 'function');
        await page.evaluate(() => _i18nReady);
        await page.evaluate(async dir => {
            document.getElementById('scan-path').value = dir;
            await scanFolder();
            matchedResults = scannedFiles.map((file, i) => ({ original: file, confidence: 95, alternatives: [],
                match: { id: `s-${i}`, source: 'stashdb', title: `New ${i}`, release_date: '2024-02-02',
                         site: 'Elsewhere', performers: ['Zed'], tags: ['new'], description: 'New plot' } }));
            displayMatches(true);
        }, folder);

        await page.click('#patch-open-btn');
        check(await page.evaluate(() => !document.getElementById('patch-modal').classList.contains('hidden')),
              '"Update metadata…" opens beside "Write All NFOs"');
        check(await page.evaluate(() => document.getElementById('patch-apply').disabled), 'nothing can be applied before a preview');

        await page.select('#patch-mode', 'nfo_only');
        await page.click('#patch-modal input[value="title"]');
        await page.click('#patch-preview');
        await page.waitForFunction(() => document.querySelectorAll('#patch-diff .patch-file').length > 0, WAIT);
        const diff = await page.evaluate(() => document.getElementById('patch-diff').textContent);
        check(diff.includes('Old 0 → New 0') && diff.includes('Old 2 → New 2'), 'the preview shows each before and after', diff.slice(0, 120));
        check(!diff.includes('Elsewhere'), 'and nothing for fields not ticked');

        await page.click('#patch-modal input[value="site"]');
        check(await page.evaluate(() => document.getElementById('patch-apply').disabled &&
              document.getElementById('patch-summary').textContent === t('patch.stale')),
              'changing the fields asks for a new preview');
        await page.click('#patch-modal input[value="site"]');
        await page.click('#patch-preview');
        await page.waitForFunction(() => !document.getElementById('patch-apply').disabled, WAIT);
        await page.click('#patch-apply');
        await page.waitForFunction(() => document.getElementById('patch-modal').classList.contains('hidden'), WAIT);

        const patched = videos.map(v => fs.readFileSync(v.replace(/\.mp4$/, '.nfo'), 'utf8'));
        check(patched.every((text, i) => text.includes(`<title>New ${i}</title>`)), 'each NFO has its new title');
        check(patched.every((text, i) => text.includes(`<premiered>2020-01-0${i + 1}</premiered>`) && text.includes('<studio>Studio</studio>')
              && text.includes('<tag>keep</tag>') && text.includes('<name>Ann</name>') && text.includes('<custom>other tool</custom>')),
              'and everything else in it is as it was');
        check(videos.every(v => hash(v) === before[v]), 'the media bytes are identical');
        check(JSON.stringify(fs.readdirSync(folder).sort()) === JSON.stringify(names), 'no file was renamed or added');
        check(await page.evaluate(() => document.getElementById('toast-container').textContent.includes(t('patch.done', { n: 3 }))),
              'the result is reported');

        // A remux plan says what it would write, and which files cannot be tagged; nothing is applied here.
        const clip = path.join(folder, 'clip.mkv');
        const made = spawnSync('ffmpeg', ['-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'testsrc=duration=1:size=64x64:rate=5',
                                          '-metadata', 'title=Old clip', '-c:v', 'mpeg4', clip]);
        if (made.status !== 0) {
            console.log('  SKIP  remux preview: no ffmpeg on this machine');
        } else {
            await page.evaluate(async dir => {
                document.getElementById('scan-path').value = dir;
                await scanFolder();
                matchedResults = scannedFiles.map((file, i) => ({ original: file, confidence: 95, alternatives: [],
                    match: { id: `s-${i}`, source: 'stashdb', title: `Newer ${i}` } }));
                displayMatches(true);
            }, folder);
            const clipBytes = hash(clip);
            await page.click('#patch-open-btn');
            await page.select('#patch-mode', 'remux_only');
            // The ticked fields stay as they were left; make sure title is one of them.
            await page.evaluate(() => { const box = document.querySelector('#patch-modal input[value="title"]'); if (!box.checked) box.click(); });
            await page.click('#patch-preview');
            await page.waitForFunction(() => document.querySelectorAll('#patch-diff .patch-file').length > 0, WAIT);
            const plan = await page.evaluate(() => ({ summary: document.getElementById('patch-summary').textContent,
                                                      diff: document.getElementById('patch-diff').textContent }));
            const expected = await page.evaluate(size => t('patch.remux_cost', { size: formatFileSize(size) }), 2 * fs_size(clip));
            check(plan.summary.includes(expected) && plan.summary.includes(await page.evaluate(() => t('patch.summary', { n: 1, total: 4 }))),
                  'a remux plan shows how much it writes, counting only files it can write', plan.summary);
            check(plan.diff.includes(await page.evaluate(() => t('patch.cannot_tag', { reason: '' }).split(':')[0])),
                  'and says which files cannot be tagged at all');
            check(hash(clip) === clipBytes && videos.every(v => hash(v) === before[v]), 'and previewing changed nothing');
        }
    } finally {
        await browser.close();
        fs.rmSync(folder, { recursive: true, force: true });
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — metadata updates show their diff and change only what was ticked.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
