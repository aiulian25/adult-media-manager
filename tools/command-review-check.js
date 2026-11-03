#!/usr/bin/env node
/**
 * Regression guard: twenty match cards are reviewed from the keyboard alone, a
 * key typed in a field runs nothing, and the command palette follows the focused
 * card and the language (R14).
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/command-review-check.js
 *
 * The match results are synthetic and set in the page; confirmations are
 * answered in the page, so nothing is recorded on the server and no file exists.
 * Every action after loading is a key press.
 */

const URL = process.env.AMM_URL || 'http://127.0.0.1:8000';
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';
const EXIT_SKIPPED = 77;
const CARDS = 20;
const DECISION_KEYS = ['a', 'x', 'p'];   // accept, reject, later — in turn
const TAB_LIMIT = 60;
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

const current = page => page.evaluate(() => {
    const card = document.querySelector('#results-container .is-current, .is-current');
    return card ? Number(card.id.replace('match-item-', '')) : null;
});
const state = page => page.evaluate(() => ({
    selected: [...selectedMatchIndices].sort((a, b) => a - b),
    postponed: matchedResults.map((r, i) => r.postponed ? i : null).filter(i => i !== null),
    filter: matchFilter,
}));
const paletteOpen = page => page.evaluate(() => !document.getElementById('command-modal').classList.contains('hidden'));

async function tabTo(page, test) {
    for (let step = 0; step < TAB_LIMIT; step++) {
        await page.keyboard.press('Tab');
        if (await page.evaluate(test)) return true;
    }
    return false;
}

(async () => {
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    try {
        const page = await browser.newPage();
        await page.setViewport({ width: 1280, height: 900 });
        const confirmations = [];
        await page.setRequestInterception(true);
        page.on('request', request => {
            if (!request.url().endsWith('/api/confirm-match')) return request.continue();
            confirmations.push(JSON.parse(request.postData()).oshash);
            return request.respond({ status: 200, contentType: 'application/json', body: '{"ok":true}' });
        });
        await page.goto(URL, { waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => typeof openCommandPalette === 'function' && typeof displayMatches === 'function');
        await page.evaluate(() => _i18nReady);

        // ── Before there is anything to review ─────────────────────────────
        await page.keyboard.press('?');
        await page.waitForFunction(() => !document.getElementById('command-modal').classList.contains('hidden'), WAIT);
        const empty = await page.evaluate(() => ({
            context: document.getElementById('command-context').textContent,
            labels: [...document.querySelectorAll('#command-list .command-label')].map(e => e.textContent),
        }));
        check(empty.context === await page.evaluate(() => t('commands.context_none')), '? opens the palette, which says there is nothing to review');
        check(!empty.labels.includes(await page.evaluate(() => t('commands.cmd_accept'))), 'and offers no review command yet');
        await page.keyboard.press('Escape');
        check(!(await paletteOpen(page)), 'Escape closes it');

        await page.evaluate(count => {
            const hash = i => i.toString(16).padStart(16, '0');
            matchedResults = Array.from({ length: count }, (_, i) => ({
                original: { path: `/synthetic/Scene ${i}.mp4`, filename: `Scene ${i}.mp4`, oshash: hash(i + 1), size: 1024 },
                match: { id: `s-${i}`, source: 'stashdb', title: `Title ${i}`, site: 'Studio', performers: ['Ann'] },
                confidence: 70, alternatives: i === 1 ? [{ id: 'alt', source: 'stashdb', title: 'Other' }] : [],
            }));
            scannedFiles = matchedResults.map(r => r.original);
            displayMatches(true);   // every matched card starts selected, as after a real match
            document.activeElement.blur();
        }, CARDS);

        // ── Twenty cards, keyboard only ─────────────────────────────────────
        await page.keyboard.press('j');
        check(await current(page) === 0, 'j starts the review on the first card', String(await current(page)));
        await page.keyboard.press('c');
        check(await current(page) === 0 && !(await page.evaluate(() =>
            document.querySelector('#match-item-0 [data-alts]').hidden === false)), 'a command that does not apply does nothing');
        await page.keyboard.press('j');
        await page.keyboard.press('c');
        check(await page.evaluate(() => document.querySelector('#match-item-1 [data-alts]').hidden === false),
              'c opens the alternatives to compare');
        await page.keyboard.press('k');
        check(await current(page) === 0, 'k goes back');

        const expected = { selected: [], postponed: [] };
        for (let i = 0; i < CARDS; i++) {
            const key = DECISION_KEYS[i % DECISION_KEYS.length];
            await page.keyboard.press(key);
            if (key === 'a') expected.selected.push(i);
            if (key === 'p') expected.postponed.push(i);
        }
        await page.waitForFunction(n => matchedResults.filter(r => r.user_confirmed).length === n, WAIT, expected.selected.length)
            .catch(() => null);
        const reviewed = await state(page);
        check(JSON.stringify(reviewed.selected) === JSON.stringify(expected.selected), 'accepted cards are the ones selected for the rename',
              reviewed.selected.join(','));
        check(JSON.stringify(reviewed.postponed) === JSON.stringify(expected.postponed), 'postponed ones are marked for later, and left out',
              reviewed.postponed.join(','));
        check(confirmations.length === expected.selected.length, 'each accepted match is confirmed once', `${confirmations.length}`);
        check(await current(page) === CARDS - 1, 'the review ends on the last card');
        check(await page.evaluate(label => document.querySelector('#match-item-2 [data-badge]').textContent.includes(label),
                                  await page.evaluate(() => t('commands.later_badge'))), 'a postponed card says Later');
        check(await page.evaluate(() => document.getElementById('command-status').textContent.length > 0),
              'each decision is announced to screen readers');

        await page.keyboard.press('e');
        await page.waitForFunction(() => !document.getElementById('manual-edit-modal').classList.contains('hidden'), WAIT);
        await page.keyboard.press('Escape');
        await page.waitForFunction(() => document.getElementById('manual-edit-modal').classList.contains('hidden'), WAIT);
        check(await page.evaluate(() => document.activeElement.id) === `match-item-${CARDS - 1}`, 'e edits the card and Escape comes back to it');

        // A dialog whose focus is on a button, not a field: its keys are its own.
        await page.evaluate(() => showConfirmModal('Delete?', () => {}));
        await page.waitForFunction(() => document.activeElement.id === 'confirm-modal-cancel', WAIT);
        const underDialog = await state(page);
        for (const key of ['x', 'k', 'f', '?']) await page.keyboard.press(key);
        check(JSON.stringify(await state(page)) === JSON.stringify(underDialog) && await current(page) === CARDS - 1
              && !(await paletteOpen(page)), 'keys do nothing while a dialog is open');
        await page.keyboard.press('Escape');

        await page.keyboard.press('f');
        check((await state(page)).filter === 'review', 'f moves to the next filter');
        await page.keyboard.press('f');
        await page.keyboard.press('f');
        await page.keyboard.press('f');
        await page.keyboard.press('f');
        check((await state(page)).filter === 'all', 'and comes round to All');

        // ── Typing in a field never runs a command ─────────────────────────
        const before = await state(page);
        const template = await page.evaluate(() => document.getElementById('template').value);
        await page.focus('#template');
        await page.keyboard.type('axpjkcef?');
        const typed = await page.evaluate(() => document.getElementById('template').value);
        check(typed.includes('axpjkcef?'), 'the keys are typed into the field', typed);
        check(JSON.stringify(await state(page)) === JSON.stringify(before) && !(await paletteOpen(page))
              && confirmations.length === expected.selected.length, 'and nothing else happens');
        await page.evaluate(value => {
            const field = document.getElementById('template');
            field.value = value;
            field.dispatchEvent(new Event('input'));
            field.blur();
        }, template);

        // ── The palette follows focus and the language ─────────────────────
        await page.focus('#match-item-4 .match-cb');
        await page.keyboard.press('?');
        await page.waitForFunction(() => !document.getElementById('command-modal').classList.contains('hidden'), WAIT);
        check(await page.evaluate(() => document.getElementById('command-context').textContent) ===
              await page.evaluate(() => t('commands.context_card', { name: 'Title 4' })), 'the palette names the focused card');
        await page.keyboard.type('later');
        check(await page.evaluate(() => document.querySelectorAll('#command-list .command-option').length) === 1,
              'typing in the palette filters it and runs nothing');
        await page.keyboard.press('Enter');
        await page.waitForFunction(() => document.getElementById('command-modal').classList.contains('hidden'), WAIT);
        await page.waitForFunction(() => matchedResults[4].postponed === true, WAIT).catch(() => null);
        check(await page.evaluate(() => matchedResults[4].postponed === true), 'Enter runs the command on that card');

        await page.evaluate(async () => { localStorage.setItem('amm_locale', 'de'); await loadI18n(); });
        await page.keyboard.press('?');
        await page.waitForFunction(() => !document.getElementById('command-modal').classList.contains('hidden'), WAIT);
        const german = await page.evaluate(() => [...document.querySelectorAll('#command-list .command-label')].map(e => e.textContent));
        check(german.includes('Nächste Karte') && !german.includes('Next card'), 'in German the palette is German', german[1]);

        // ── Changing a key, from the keyboard ──────────────────────────────
        const reachedChange = await tabTo(page, () => (document.activeElement.getAttribute('aria-label') || '')
            === t('commands.change_for', { command: t('commands.cmd_accept') }));
        check(reachedChange, 'Tab reaches the accept command\'s Change button');
        await page.keyboard.press('Enter');
        await page.keyboard.press('Enter');
        check(await page.evaluate(() => document.getElementById('command-capture').textContent ===
              t('commands.capture_reserved', { key: 'Enter' })) && await paletteOpen(page), 'a reserved key is refused');
        await page.keyboard.press('x');
        check(await page.evaluate(() => document.getElementById('command-capture').textContent.includes(t('commands.cmd_reject'))),
              'a key another command uses is refused');
        await page.keyboard.press('z');
        check(await page.evaluate(() => JSON.parse(localStorage.getItem('amm_command_keys')).accept === 'z'), 'a free key is kept');
        await page.keyboard.press('Escape');
        check(!(await paletteOpen(page)), 'Escape then closes the palette');
        await page.focus('#match-item-5 .match-cb');
        await page.keyboard.press('z');
        await page.waitForFunction(() => selectedMatchIndices.has(5), WAIT).catch(() => null);
        check(await page.evaluate(() => selectedMatchIndices.has(5)), 'and the new key accepts');

        await page.keyboard.press('?');
        await page.waitForFunction(() => !document.getElementById('command-modal').classList.contains('hidden'), WAIT);
        check(await tabTo(page, () => document.activeElement.id === 'command-reset'), 'Tab reaches Reset keys');
        await page.keyboard.press('Enter');
        check(await page.evaluate(() => localStorage.getItem('amm_command_keys') === null), 'which puts the defaults back');
        await page.keyboard.press('Escape');
        await page.evaluate(async () => { localStorage.setItem('amm_locale', 'en'); await loadI18n(); });
    } finally {
        await browser.close();
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — match review works from the keyboard, and typing never runs a command.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
