#!/usr/bin/env node
/**
 * Regression guard: the manual editor, its errors, NFO actions and picker
 * failures read in the chosen language, and a language that fails to load
 * shows English, never raw keys (F26).
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/locale-render-check.js
 *
 * Every server call these paths make is answered in the page, so nothing is
 * written; the locale files themselves come from the server under test.
 */

const fs = require('fs');
const path = require('path');

const URL = process.env.AMM_URL || 'http://127.0.0.1:8000';
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';
const EXIT_SKIPPED = 77;
const LOCALES = ['en', 'de', 'es', 'fr', 'ja', 'pt'];
const UNLOADABLE = 'de';
const NARROW = { width: 640, height: 720 };
const RAW_KEY = /^[a-z]+(\.[a-z0-9_]+)+$/;
const FAILURE = 'disk full';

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

const dictionaries = Object.fromEntries(LOCALES.map(locale => [locale, JSON.parse(
    fs.readFileSync(path.join(__dirname, '..', 'app', 'static', 'locales', `${locale}.json`), 'utf8'))]));
const fill = (text, values) => Object.entries(values).reduce((out, [k, v]) => out.split(`{${k}}`).join(v), text);

/** The server's setting is what the app follows, so the language is chosen
 *  there — on the throwaway server under test — as Settings would. */
async function chooseLocale(locale) {
    const response = await fetch(`${URL}/api/settings`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ locale }),
    });
    if (!response.ok) throw new Error(`could not choose ${locale}: HTTP ${response.status}`);
}

async function openIn(page, locale) {
    await chooseLocale(locale);
    await page.evaluateOnNewDocument(chosen => localStorage.setItem('amm_locale', chosen), locale);
    await page.goto(URL, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => typeof _i18nReady !== 'undefined' && typeof openManualEditModal === 'function');
    await page.evaluate(() => _i18nReady);
    await page.evaluate(() => new Promise(resolve => setTimeout(resolve, 300)));   // server prefs settle
}

/** Everything the manual editor shows: [key, what is on screen] for each translated element. */
const editorTexts = page => page.evaluate(() => {
    openManualEditModal({ path: '/m/one.mp4', filename: 'one.mp4' });
    return [...document.querySelectorAll('#manual-edit-modal [data-i18n]')].map(element => {
        const attribute = element.getAttribute('data-i18n-attr');
        return [element.getAttribute('data-i18n'), attribute ? element.getAttribute(attribute) : element.textContent];
    });
});

async function failingPaths(page) {
    return page.evaluate(async failure => {
        const realFetch = window.fetch;
        window.fetch = async (input, settings) => {
            const address = String(input);
            if (address.startsWith('/api/extract-thumbnails')) return new Response('{}', { status: 500 });
            if (address.startsWith('/api/write-nfo')) {
                return new Response(JSON.stringify({ detail: failure }), { status: 500, headers: { 'content-type': 'application/json' } });
            }
            return realFetch(input, settings);
        };
        await generateThumbnails();
        const thumbnails = document.getElementById('manual-thumbnails-grid').textContent.trim();
        closeManualEditor();

        window.electronAPI = { pickPaths: () => Promise.reject(new Error(failure)) };
        await nativePick('folder');
        const picker = document.getElementById('status-text').textContent;
        delete window.electronAPI;

        const button = Object.assign(document.createElement('button'), { id: 'nfo-btn-0' });
        document.body.appendChild(button);
        matchedResults = [{ original: { path: '/m/one.mp4' }, match: { title: 'One' } }];
        await writeNfo(0);
        const nfo = { status: document.getElementById('status-text').textContent, label: button.getAttribute('aria-label') };
        button.remove();
        window.fetch = realFetch;
        return { thumbnails, picker, nfo };
    }, FAILURE);
}

(async () => {
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });

    for (const locale of LOCALES) {
        const words = dictionaries[locale];
        const page = await browser.newPage();
        await page.setViewport(NARROW);
        await openIn(page, locale);
        check(await page.evaluate(() => document.documentElement.lang) === locale, `${locale}: the page says it is ${locale}`);

        const shown = await editorTexts(page);
        const wrong = shown.filter(([key, text]) => text !== words[key]).map(([key, text]) => `${key}=${JSON.stringify(text)}`);
        check(shown.length >= 20 && wrong.length === 0, `${locale}: the manual editor reads in ${locale}`, wrong.slice(0, 3).join(', '));

        const outside = await page.evaluate(ids => ids.filter(id => {
            const box = document.getElementById(id).getBoundingClientRect();
            const frame = document.querySelector('#manual-edit-modal .modal-content').getBoundingClientRect();
            return box.width === 0 || box.left < frame.left || box.right > frame.right;
        }), ['manual-edit-save', 'manual-edit-cancel', 'manual-add-performer', 'manual-add-tag', 'manual-generate-thumbnails']);
        check(outside.length === 0, `${locale}: long labels stay inside the editor at 640 px`, outside.join(', '));

        const errors = await failingPaths(page);
        const expectedThumbnails = fill(words['thumbnail.error'], { message: words['thumbnail.extract_failed'] });
        check(errors.thumbnails === expectedThumbnails, `${locale}: a thumbnail failure reads in ${locale}`, errors.thumbnails);
        check(errors.picker === fill(words['error.browse_failed'], { message: FAILURE }),
              `${locale}: a picker failure reads in ${locale}`, errors.picker);
        check(errors.nfo.status === fill(words['match.nfo_write_failed'], { reason: FAILURE })
              && errors.nfo.label === words['match.write_nfo'], `${locale}: an NFO failure reads in ${locale}`, JSON.stringify(errors.nfo));
        const raw = [errors.thumbnails, errors.picker, errors.nfo.status, ...shown.map(([, text]) => text)]
            .filter(text => RAW_KEY.test(String(text).trim()));
        check(raw.length === 0, `${locale}: no raw key is shown`, raw.join(', '));
        await page.close();
    }

    // A language that cannot be loaded falls back to English, not to keys.
    const page = await browser.newPage();
    await page.setRequestInterception(true);
    page.on('request', request => (request.url().endsWith(`/static/locales/${UNLOADABLE}.json`)
        ? request.respond({ status: 404, body: '' }) : request.continue()));
    await openIn(page, UNLOADABLE);
    check(await page.evaluate(() => document.documentElement.lang) === 'en', `an unloadable ${UNLOADABLE} falls back to English`);
    const shown = await editorTexts(page);
    const notEnglish = shown.filter(([key, text]) => text !== dictionaries.en[key]).map(([key]) => key);
    check(notEnglish.length === 0, 'and the editor reads in English, not raw keys', notEnglish.slice(0, 3).join(', '));

    await chooseLocale('en');
    await browser.close();
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — editor, errors and fallback read in every language.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
