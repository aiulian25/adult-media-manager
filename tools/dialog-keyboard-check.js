#!/usr/bin/env node
/**
 * Regression guard: the folder picker and the dialogs work from the keyboard (F25).
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/dialog-keyboard-check.js
 *
 * Folder rows were clickable divs no key could reach, the picker's key handler
 * took Space and Enter from every control while it was open (Space on Cancel
 * ticked a file instead), and most dialogs neither kept Tab inside, closed on
 * Escape, nor gave focus back. /api/browse is answered in the page, so no real
 * folder is read; everything else is the real UI driven by real key presses.
 */

const URL = process.env.AMM_URL || 'http://127.0.0.1:8000';
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';
const EXIT_SKIPPED = 77;
const TAB_LIMIT = 40;
const THEMES = ['', 'dark', 'light'];
const ZOOMED = { width: 640, height: 400 };   // a 1280×800 window at 200 %
const STACKED_TOASTS = 4;   // a few results in a row, as a backup, a restore and an error leave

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

const LISTINGS = {
    '/root': [
        { name: 'alpha', path: '/root/alpha', type: 'directory' },
        { name: 'beta', path: '/root/beta', type: 'directory' },
    ],
    '/root/beta': [
        { name: 'nested', path: '/root/beta/nested', type: 'directory' },
        { name: 'one.mp4', path: '/root/beta/one.mp4', type: 'file', size: 1000 },
        { name: 'two.mp4', path: '/root/beta/two.mp4', type: 'file', size: 2000 },
    ],
};

const focused = page => page.evaluate(() => {
    const element = document.activeElement;
    const modal = element && element.closest('.modal');
    return {
        id: element && element.id,
        modal: modal ? modal.id : null,
        row: element && element.classList.contains('b-row') ? element.querySelector('.b-name').textContent : null,
    };
});
const isOpen = (page, id) => page.evaluate(i => !document.getElementById(i).classList.contains('hidden'), id);
const settle = page => page.evaluate(() => new Promise(resolve => setTimeout(resolve, 50)));
// Whether each button is on screen and is what a click at its centre would hit.
const clickable = (page, ids) => page.evaluate(names => names.map(id => {
    const box = document.getElementById(id).getBoundingClientRect();
    const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
    const ok = box.bottom <= innerHeight && box.right <= innerWidth && !!hit && hit.closest('#' + id) !== null;
    const where = `${Math.round(box.left)},${Math.round(box.top)} ${Math.round(box.width)}×${Math.round(box.height)} in ${innerWidth}×${innerHeight}, under ${hit ? (hit.id || hit.className || hit.tagName) : 'nothing'}`;
    return { id, ok, where };
}), ids);

async function tabUntil(page, predicate, shift = false) {
    for (let step = 0; step < TAB_LIMIT; step++) {
        if (shift) await page.keyboard.down('Shift');
        await page.keyboard.press('Tab');
        if (shift) await page.keyboard.up('Shift');
        const now = await focused(page);
        if (predicate(now)) return now;
    }
    return null;
}

async function openPickerFromKeyboard(page) {
    await page.focus('#btn-browse');
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => document.querySelector('#browse-list .b-row'));
    await settle(page);
}

(async () => {
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    const page = await browser.newPage();
    page.on('dialog', dialog => dialog.dismiss());
    await page.goto(URL, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => typeof openBrowseModal === 'function' && typeof showConfirmModal === 'function');
    await page.evaluate(listings => {
        const realFetch = window.fetch;
        window.fetch = async (input, settings) => {
            const address = String(input);
            if (!address.startsWith('/api/browse')) return realFetch(input, settings);
            const path = new window.URL(address, location.href).searchParams.get('path');
            return new Response(JSON.stringify({ path, items: listings[path] || [] }),
                                { headers: { 'content-type': 'application/json' } });
        };
        document.getElementById('scan-path').value = '/root';
    }, LISTINGS);

    // ── The folder picker, keyboard only ────────────────────────────────────
    await openPickerFromKeyboard(page);
    check((await focused(page)).modal === 'browse-modal', 'opening the picker moves focus into it');

    let escaped = null;
    for (let step = 0; step < TAB_LIMIT && !escaped; step++) {
        await page.keyboard.press('Tab');
        const now = await focused(page);
        if (now.modal !== 'browse-modal') escaped = now.id || '(page)';
    }
    check(!escaped, 'Tab stays inside the picker', escaped ? `reached ${escaped}` : '');

    const row = await tabUntil(page, now => now.row !== null);
    check(row !== null, 'a folder row can be reached with Tab', row ? row.row : 'no row took focus');
    await page.keyboard.press('ArrowDown');
    check((await focused(page)).row === 'beta/', 'arrow keys move between folders', (await focused(page)).row);
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => currentBrowsePath === '/root/beta').catch(() => {});
    await settle(page);
    check(await page.evaluate(() => currentBrowsePath) === '/root/beta', 'Enter opens the folder');
    check((await focused(page)).row === 'nested/', 'focus lands on the new listing', (await focused(page)).row);

    await page.focus('#browse-mode-files');
    await page.keyboard.press('Space');
    await page.waitForFunction(() => document.querySelector('#browse-list .b-row.file'));
    await settle(page);
    const fileRow = await tabUntil(page, now => now.row !== null);
    if (fileRow) await page.keyboard.press('ArrowDown');
    check((await focused(page)).row === 'one.mp4', 'a file row can be reached', (await focused(page)).row);
    await page.keyboard.press('Space');
    check(await page.evaluate(() => selectedFiles.length) === 1, 'Space on a file selects it');
    check(await page.evaluate(() => document.activeElement.getAttribute('aria-checked')) === 'true',
          'the selected file reports it to assistive technology');

    await page.focus('#browse-cancel');
    await page.keyboard.press('Space');
    await settle(page);
    check(!(await isOpen(page, 'browse-modal')), 'Space on Cancel closes the picker');
    check(await page.evaluate(() => selectedFiles.length) === 1, 'and does not touch the selection');
    check((await focused(page)).id === 'btn-browse', 'focus returns to the Browse button', (await focused(page)).id);

    await openPickerFromKeyboard(page);
    await page.keyboard.press('Escape');
    await settle(page);
    check(!(await isOpen(page, 'browse-modal')), 'Escape closes the picker');
    check((await focused(page)).id === 'btn-browse', 'and gives focus back', (await focused(page)).id);

    await openPickerFromKeyboard(page);
    await page.evaluate(() => document.body.appendChild(Object.assign(document.createElement('div'), { className: 'context-menu' })));
    await page.keyboard.press('Escape');
    check(await isOpen(page, 'browse-modal'), 'Escape with a context menu open leaves the dialog alone');
    await page.evaluate(() => document.querySelector('.context-menu').remove());
    await page.keyboard.press('Escape');

    // ── The confirm dialog ──────────────────────────────────────────────────
    await page.evaluate(() => { window._confirmed = 0; showConfirmModal('Delete?', () => { window._confirmed++; }); });
    await settle(page);
    check((await focused(page)).id === 'confirm-modal-cancel', 'a confirmation starts on Cancel', (await focused(page)).id);
    await page.keyboard.press('Space');
    await settle(page);
    check(!(await isOpen(page, 'confirm-modal')) && await page.evaluate(() => window._confirmed) === 0,
          'Space on Cancel cancels');
    await page.evaluate(() => showConfirmModal('Delete?', () => { window._confirmed++; }));
    await settle(page);
    await page.keyboard.press('Escape');
    await settle(page);
    check(!(await isOpen(page, 'confirm-modal')) && await page.evaluate(() => window._confirmed) === 0,
          'Escape cancels a confirmation');

    // ── A confirmation over another dialog hands focus back inside it ───────
    await page.evaluate(() => document.getElementById('library-modal').classList.remove('hidden'));
    await settle(page);
    await page.focus('#library-ok');
    await page.evaluate(() => showConfirmModal('Clear?', () => {}));
    await settle(page);
    await page.keyboard.press('Escape');
    await settle(page);
    check(await isOpen(page, 'library-modal') && (await focused(page)).id === 'library-ok',
          'closing a confirmation returns focus inside the dialog below', (await focused(page)).id);
    await page.keyboard.press('Escape');
    await settle(page);
    check(!(await isOpen(page, 'library-modal')), 'then Escape closes that dialog too');

    // ── The metadata editor: edit, cancel, focus comes back ─────────────────
    await page.focus('#btn-browse');
    await page.evaluate(() => openManualEditModal({ path: '/root/beta/one.mp4', filename: 'one.mp4' }));
    await settle(page);
    check((await focused(page)).modal === 'manual-edit-modal', 'the editor takes focus when it opens');
    const title = await tabUntil(page, now => now.id === 'manual-title');
    check(title !== null, 'the title field is reached with Tab');
    await page.keyboard.type('Edited title');
    check(await page.evaluate(() => document.getElementById('manual-title').value) === 'Edited title',
          'typing edits the field');
    await page.keyboard.press('Escape');
    await settle(page);
    check(!(await isOpen(page, 'manual-edit-modal')), 'Escape cancels the editor');
    check((await focused(page)).id === 'btn-browse', 'focus returns to where it was', (await focused(page)).id);

    // ── Semantics every dialog shares ───────────────────────────────────────
    const semantics = await page.evaluate(() => [...document.querySelectorAll('.modal')].map(modal => {
        const title = document.getElementById(modal.getAttribute('aria-labelledby') || '');
        const close = modal.querySelector('.modal-close');
        return {
            id: modal.id,
            dialog: modal.getAttribute('role') === 'dialog' && modal.getAttribute('aria-modal') === 'true',
            titled: !!(title && title.textContent.trim()),
            closeNamed: !close || !!(close.getAttribute('aria-label') || '').trim(),
            cancellable: !!modal.querySelector('[data-dialog-cancel]'),
        };
    }));
    for (const dialog of semantics) {
        check(dialog.dialog && dialog.titled && dialog.closeNamed && dialog.cancellable,
              `${dialog.id} is a titled dialog with a named close and an Escape action`, JSON.stringify(dialog));
    }

    const labels = await page.evaluate(() => ['manual-stashdb-url', 'manual-tpdb-url', 'manual-title', 'manual-description',
        'manual-site', 'manual-date', 'manual-performer-input', 'manual-tag-input', 'manual-quality']
        .filter(id => !document.getElementById(id).labels.length));
    check(labels.length === 0, 'every manual-editor field has its label', labels.join(', '));
    check(await page.evaluate(() => (document.getElementById('manual-date').getAttribute('aria-describedby') || '')
        .split(' ').includes('manual-date-error')), 'the date field announces its error');

    // ── Visible focus in every theme ────────────────────────────────────────
    await openPickerFromKeyboard(page);
    await tabUntil(page, now => now.row !== null);
    for (const theme of THEMES) {
        const ring = await page.evaluate(name => {
            if (name) document.documentElement.setAttribute('data-theme', name);
            else document.documentElement.removeAttribute('data-theme');
            const style = getComputedStyle(document.activeElement);
            return { style: style.outlineStyle, width: parseFloat(style.outlineWidth) };
        }, theme);
        check(ring.style !== 'none' && ring.width >= 2, `a focused row shows a ring (${theme || 'default'} theme)`,
              JSON.stringify(ring));
    }
    await page.evaluate(() => document.documentElement.removeAttribute('data-theme'));
    await page.keyboard.press('Escape');

    // ── 200 % zoom keeps the actions on screen ──────────────────────────────
    await page.setViewport(ZOOMED);
    await openPickerFromKeyboard(page);
    // Folder mode, where Select is live: a disabled button takes no clicks at any zoom.
    await page.evaluate(() => updateBrowseSelectionMode('folder'));
    await settle(page);
    for (const button of await clickable(page, ['browse-cancel', 'browse-select'])) {
        check(button.ok, `${button.id} is visible and clickable at 200 %`, button.where);
    }
    await page.keyboard.press('Escape');

    // ── A toast never covers a confirmation's buttons ───────────────────────
    await page.evaluate(count => {
        for (let i = 0; i < count; i++) showToast('Backup and restore', `Backup saved: backup-${i}.zip`, 'success', 60000);
        showConfirmModal('Delete?', () => {});
    }, STACKED_TOASTS);
    await settle(page);
    for (const button of await clickable(page, ['confirm-modal-cancel', 'confirm-modal-ok'])) {
        check(button.ok, `${button.id} is clickable while a toast shows`, button.where);
    }
    await page.keyboard.press('Escape');
    await page.evaluate(() => document.getElementById('toast-container').replaceChildren());

    await browser.close();
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — the picker and dialogs work from the keyboard.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
