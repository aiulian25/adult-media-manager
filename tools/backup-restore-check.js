#!/usr/bin/env node
/**
 * Regression guard: Settings → Backup and restore makes a backup, refuses a
 * damaged one, reviews a restore before running it, and restores (R11).
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/backup-restore-check.js
 *
 * Runs against a throwaway native-mode server, as the check gate starts. It
 * restores only the backup it has just made, so the server's state ends as it
 * began; a damaged copy goes through the system temp folder and is removed.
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

const rowNames = page => page.evaluate(() => [...document.querySelectorAll('#backup-list .watch-path')].map(e => e.textContent));
const toasts = page => page.evaluate(() => document.getElementById('toast-container').textContent);

(async () => {
    const folder = fs.mkdtempSync(path.join(os.tmpdir(), 'amm-backup-check-'));
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    try {
        const page = await browser.newPage();
        await page.goto(URL, { waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => typeof refreshBackups === 'function' && typeof openSettingsModal === 'function');
        await page.evaluate(() => _i18nReady);
        await page.evaluate(() => openSettingsModal());
        const before = await rowNames(page);

        await page.click('#backup-create');
        await page.waitForFunction(count => document.querySelectorAll('#backup-list .watch-path').length > count, WAIT, before.length);
        const made = (await rowNames(page)).find(name => !before.includes(name));
        check(Boolean(made) && made.startsWith('backup-'), '"Back up now" adds a backup to the list', made);
        check((await toasts(page)).includes(made), 'and says where it went');

        const downloaded = await page.evaluate(async name => {
            const link = [...document.querySelectorAll('#backup-list a')].find(a => a.href.endsWith(encodeURIComponent(name)));
            const response = await fetch(link.href);
            const bytes = new Uint8Array(await response.arrayBuffer());
            return { ok: response.ok, type: response.headers.get('content-type'), zip: bytes[0] === 0x50 && bytes[1] === 0x4b, size: bytes.length };
        }, made);
        check(downloaded.ok && downloaded.zip && downloaded.type === 'application/zip', 'Download serves the zip', JSON.stringify(downloaded));

        const damaged = path.join(folder, 'not-a-backup.zip');
        fs.writeFileSync(damaged, 'not a zip archive');
        const listedBefore = await rowNames(page);
        await (await page.$('#backup-file')).uploadFile(damaged);
        await page.waitForFunction(() => document.getElementById('toast-container').textContent.includes('not a readable zip'), WAIT);
        check(JSON.stringify(await rowNames(page)) === JSON.stringify(listedBefore), 'a file that is not a backup is refused and not added');

        const row = await page.evaluateHandle(name => [...document.querySelectorAll('#backup-list .watch-row')]
            .find(r => r.querySelector('.watch-path').textContent === name), made);
        const review = await row.evaluateHandle(r => [...r.querySelectorAll('button')].find(b => b.textContent === t('backup.review')));
        await review.click();
        await page.waitForFunction(() => !document.getElementById('backup-preview').hidden, WAIT);
        const preview = await page.evaluate(() => ({
            text: document.getElementById('backup-preview').textContent,
            rows: document.querySelectorAll('#backup-preview .backup-stores tbody tr').length,
            restorable: !document.getElementById('backup-restore').disabled,
        }));
        check(preview.text.includes(await page.evaluate(() => t('backup.keys_note_without'))), 'the review says the API keys stay as they are');
        check(preview.rows > 5 && preview.text.includes('history.json') && preview.text.includes('catalog.db'),
              'and lists each store\'s records now and after', `${preview.rows} rows`);
        check(preview.restorable, 'and allows the restore');

        await page.click('#backup-restore');
        await page.waitForFunction(() => !document.getElementById('confirm-modal').classList.contains('hidden'), WAIT);
        check(await page.evaluate(() => document.getElementById('confirm-modal-message').textContent === t('backup.restore_confirm')),
              'restoring asks first');
        await page.click('#confirm-modal-ok');
        await page.waitForFunction(() => document.getElementById('backup-preview').hidden, WAIT);
        const after = await rowNames(page);
        const rollback = after.find(name => name.startsWith('before-restore-'));
        check(Boolean(rollback) && (await toasts(page)).includes(rollback), 'the restore saves the state before it, and says so', rollback);

        await page.evaluate(name => [...document.querySelectorAll('#backup-list .watch-row')]
            .find(r => r.querySelector('.watch-path').textContent === name)
            .querySelectorAll('button')[1].click(), rollback);
        await page.waitForFunction(() => !document.getElementById('confirm-modal').classList.contains('hidden'), WAIT);
        check((await rowNames(page)).includes(rollback), 'deleting asks first');
        await page.click('#confirm-modal-ok');
        await page.waitForFunction(name => ![...document.querySelectorAll('#backup-list .watch-path')].some(e => e.textContent === name), WAIT, rollback);
        check(true, 'and then removes the backup');
        await page.evaluate(name => fetch('/api/backups/delete', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                                   body: JSON.stringify({ name }) }), made);
    } finally {
        await browser.close();
        fs.rmSync(folder, { recursive: true, force: true });
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — backups are made, checked, reviewed and restored from Settings.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
