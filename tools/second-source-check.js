#!/usr/bin/env node
/**
 * Regression guard: the second source is a switch in Settings, and a match it
 * finds says where it came from.
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/second-source-check.js
 *
 * Off by default; saved and shown again as it was saved. A row matched by the
 * second source carries its name, candidates from the other source are labelled,
 * and an unmatched row says both were asked.
 */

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

const switchState = page => page.evaluate(async () => {
    await openSettingsModal();
    return { ticked: document.getElementById('settings-second-source').checked,
             counts: document.getElementById('settings-second-source-counts').hidden ? ''
                 : document.getElementById('settings-second-source-counts').textContent };
});
const saved = page => page.evaluate(async () => (await (await fetch('/api/settings')).json()).second_source);

(async () => {
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    try {
        const page = await browser.newPage();
        await page.goto(URL, { waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => typeof openSettingsModal === 'function' && typeof displayMatches === 'function');
        await page.evaluate(() => _i18nReady);
        const before = await saved(page);

        console.log('the switch');
        await page.evaluate(() => fetch('/api/settings', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                            body: JSON.stringify({ second_source: false }) }));
        const off = await switchState(page);
        check(off.ticked === false, 'it is shown off when it is off', JSON.stringify(off));
        await page.evaluate(() => { document.getElementById('settings-second-source').checked = true; });
        await page.click('#settings-save');
        await page.waitForFunction(async () => (await (await fetch('/api/settings')).json()).second_source === true, WAIT);
        check(await saved(page) === true, 'ticking it and saving turns it on');
        await page.reload({ waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => typeof openSettingsModal === 'function');
        await page.evaluate(() => _i18nReady);
        check((await switchState(page)).ticked === true, 'and it is shown on after a reload');
        await page.evaluate(() => { document.getElementById('settings-second-source').checked = false; });
        await page.click('#settings-save');
        await page.waitForFunction(async () => (await (await fetch('/api/settings')).json()).second_source === false, WAIT);
        check(await saved(page) === false, 'unticking it and saving turns it off again');
        const counted = await page.evaluate(() => {
            _showSecondSourceSetting({ second_source: true, second_source_counts: { asked: 12, matched: 5, confirmed: 4 } });
            const line = document.getElementById('settings-second-source-counts');
            return line.hidden ? '' : line.textContent;
        });
        check(/12/.test(counted) && /5/.test(counted) && /4/.test(counted), 'what it has cost and gained is shown once it was used', counted);

        console.log('the cards');
        const cards = await page.evaluate(() => {
            document.getElementById('settings-modal')?.classList.add('hidden');
            const file = name => ({ path: `/synthetic/${name}.mp4`, filename: `${name}.mp4` });
            matchedResults = [
                { original: file('found'), match: { id: 's1', title: 'Found', source: 'stashdb' }, confidence: 96, coverage: 0.9,
                  second_source: { asked: 'stashdb', found: true },
                  alternatives: [{ id: 't1', title: 'Closest first', source: 'tpdb', site: 'Aurora' },
                                 { id: 's2', title: 'Same source', source: 'stashdb', site: 'Aurora' }] },
                { original: file('own'), match: { id: 't2', title: 'Own', source: 'tpdb' }, confidence: 96, coverage: 0.9 },
                { original: file('neither'), match: null, confidence: 0, second_source: { asked: 'stashdb', found: false } },
                { original: file('unasked'), match: null, confidence: 0 },
            ];
            displayMatches(true);
            document.querySelector('#match-item-0 [data-alts-toggle]').click();
            const badge = index => document.querySelector(`#match-item-${index} [data-badge]`)?.textContent.trim() || '';
            const title = index => document.querySelector(`#match-item-${index} [data-badge] span`)?.getAttribute('title') || '';
            return { badge: title(0), plain: badge(1),
                     alternatives: [...document.querySelectorAll('#match-item-0 .match-alt-meta')].map(row => row.textContent),
                     neither: document.querySelector('#match-item-2 [data-nomatch]').textContent,
                     unasked: document.querySelector('#match-item-3 [data-nomatch]').textContent };
        });
        check(/StashDB/.test(cards.badge), 'a match the second source found names it', cards.badge);
        check(cards.plain === '', 'a match from the chosen source carries no such mark', cards.plain);
        check(/ThePornDB/.test(cards.alternatives[0]) && !/StashDB|ThePornDB/.test(cards.alternatives[1]),
              'a candidate from the other source is labelled, one from the same source is not', cards.alternatives.join(' | '));
        check(/ThePornDB/.test(cards.neither) && /StashDB/.test(cards.neither), 'a row neither source resolved says both were asked',
              cards.neither);
        check(!/StashDB/.test(cards.unasked), 'a row only the chosen source was asked about says just that', cards.unasked);

        await page.evaluate(value => fetch('/api/settings', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                               body: JSON.stringify({ second_source: value }) }), before);
    } finally {
        await browser.close();
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — the second source is switched in Settings and says where its matches came from.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
