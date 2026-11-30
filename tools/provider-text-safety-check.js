#!/usr/bin/env node
/**
 * Regression guard: provider text is shown as text, never run as markup (A13).
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/provider-text-safety-check.js
 *
 * Site names are learned from every match result and tag names come from users and
 * providers. Both used to go into the manual editor's dropdowns as raw HTML, so a
 * hostile studio name ran script in the app. The page also sends a CSP that refuses
 * inline script, as a second line. Writes one known site into the server's data.
 */

const URL = process.env.AMM_URL || 'http://127.0.0.1:8000';
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';
const EXIT_SKIPPED = 77;
const SETTLE_MS = 300;
const HOSTILE_SITE = 'Hostile Studio<img src=x onerror="window.__ran=(window.__ran||0)+1">';
const HOSTILE_NETWORK = 'Net" onmouseover="window.__ran=9';
const HOSTILE_TAG = 'Tag<img src=x onerror="window.__ran=7">';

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
const later = ms => new Promise(resolve => setTimeout(resolve, ms));

(async () => {
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    try {
        const page = await browser.newPage();
        const refused = [];
        page.on('console', message => { if (/Content Security Policy|Refused to/i.test(message.text())) refused.push(message.text()); });
        const response = await page.goto(URL, { waitUntil: 'networkidle0' });
        await page.evaluate(() => _i18nReady);
        const policy = response.headers()['content-security-policy'] || '';
        check(/script-src 'self'(;|$)/.test(policy) && !/script-src[^;]*unsafe-inline/.test(policy),
              'the page refuses inline script', policy);

        await page.evaluate((name, network) => fetch('/api/known-sites', {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name, network }) }),
            HOSTILE_SITE, HOSTILE_NETWORK);
        const site = await page.evaluate(async name => {
            await searchSiteSuggestions('');
            const row = [...document.querySelectorAll('#site-suggestions li')].find(li => li.textContent.startsWith(name));
            const text = row ? row.textContent : '';
            row?.click();
            return { text, picked: document.getElementById('manual-site').value,
                     markup: !!document.querySelector('#site-suggestions img, #site-suggestions [onmouseover]') };
        }, HOSTILE_SITE);
        check(site.text.includes(HOSTILE_SITE) && site.text.includes(HOSTILE_NETWORK) && !site.markup,
              'a site and network name are shown as typed, not as markup', site.text);
        check(site.picked === HOSTILE_SITE, 'and picking it still fills the site field', site.picked);

        await page.evaluate(tag => { allTags = ['Safe', tag]; manualTags = []; filterTagSuggestions(''); }, HOSTILE_TAG);
        await later(SETTLE_MS);
        const tags = await page.evaluate(() => ({
            texts: [...document.querySelectorAll('#tag-suggestions li')].map(li => li.textContent),
            markup: !!document.querySelector('#tag-suggestions img') }));
        check(tags.texts.includes(HOSTILE_TAG) && !tags.markup, 'a tag name is shown as typed', JSON.stringify(tags.texts));

        await page.evaluate(() => { allTags = []; filterTagSuggestions('<b>new</b>'); });
        await later(SETTLE_MS);
        const create = await page.evaluate(() => ({
            text: document.querySelector('#tag-suggestions .tag-create-new')?.textContent || '',
            markup: !!document.querySelector('#tag-suggestions b') }));
        check(create.text.includes('<b>new</b>') && !create.markup, 'so is a tag being created', create.text);

        const escaped = await page.evaluate(() => escapeHtml(`<a title='x' alt="y">&</a>`));
        check(escaped === '&lt;a title=&#39;x&#39; alt=&quot;y&quot;&gt;&amp;&lt;/a&gt;',
              'escapeHtml makes text safe in either kind of attribute quote (A14)', escaped);

        check(await page.evaluate(() => !window.__ran), 'no injected script ran');
        check(refused.length === 0, 'and the policy blocked nothing the page itself needs', refused.join(' | '));
    } finally {
        await browser.close();
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — provider text is shown as text.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
