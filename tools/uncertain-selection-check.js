#!/usr/bin/env node
/**
 * Regression guard: an uncertain match is acted on only after a person picks it.
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/uncertain-selection-check.js
 *
 * Every matched row used to start ticked, Write All NFOs ignored the ticks, and a
 * rename with nothing ticked took every match. So a wrong first result could be
 * renamed, confirmed and learned from without anyone having looked at it.
 */

const URL = process.env.AMM_URL || 'http://127.0.0.1:8000';
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';
const EXIT_SKIPPED = 77;
const WAIT = { timeout: 15000, polling: 100 };
const [SETTLED, TIED, SHARED_FINGERPRINT, MEDIUM, UNMATCHED] = [0, 1, 2, 3, 4];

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

const selected = page => page.evaluate(() => [...selectedMatchIndices].sort((a, b) => a - b).join());
const uncertainNote = page => page.evaluate(() => {
    const note = document.getElementById('match-uncertain-count');
    return note.hidden ? '' : note.textContent;
});

(async () => {
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    try {
        const page = await browser.newPage();
        await page.goto(URL, { waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => typeof _takeMatchArrivals === 'function' && typeof renameFiles === 'function');
        await page.evaluate(() => _i18nReady);

        await page.evaluate(() => {
            const file = name => ({ path: `/synthetic/${name}.mp4`, filename: `${name}.mp4` });
            const scene = title => ({ id: title, title, performers: ['Avery Hart'], site: 'Aurora' });
            window.requested = [];
            window.fetch = async (route, options = {}) => {
                window.requested.push({ route: String(route), body: options.body ? JSON.parse(options.body) : null });
                return { ok: true, status: 200, json: async () => ({ previews: [], results: [], success: true }) };
            };
            matchedResults = [];
            selectedMatchIndices = new Set();
            _matchArrivals = [
                { original: file('settled'), match: scene('Settled'), confidence: 96, coverage: 0.9 },
                { original: file('tied'), match: scene('Tied'), confidence: 97, coverage: 0.9,
                  review_reasons: ['runner_up'], alternatives: [scene('Twin')] },
                { original: file('shared'), match: scene('Shared'), confidence: 95, match_method: 'fingerprint',
                  fingerprint: { queried: ['PHASH'], candidates: 2, conflicts: [] } },
                { original: file('medium'), match: scene('Medium'), confidence: 60, coverage: 0.9 },
                { original: file('unmatched'), match: null, confidence: 0, alternatives: [scene('Closest')] },
            ];
            _takeMatchArrivals();
            displayMatches(false);
        });
        check(await selected(page) === String(SETTLED), 'as results arrive, only the settled match is ticked', await selected(page));
        await page.evaluate(() => displayMatches(true));
        check(await selected(page) === String(SETTLED), 'and the same after the list is reset', await selected(page));
        check(await page.$eval('#match-sel-count', count => count.textContent) === '1', 'the count says one selected');
        check(await uncertainNote(page) === '', 'with no uncertain row included, nothing is said about them');

        const reasons = await page.evaluate(() => [1, 2].map(index =>
            document.querySelector(`#match-item-${index} .conf-review-reason`)?.textContent || ''));
        check(/fits almost as well/.test(reasons[0]), 'a tied card says why it waits', reasons[0]);
        check(/fingerprint/i.test(reasons[1]), 'and so does a shared fingerprint', reasons[1]);
        check(await page.$eval('#write-all-nfo-btn', button => /selected/i.test(button.textContent)),
              'the NFO button says it writes the selected rows');

        await page.click(`#match-item-${UNMATCHED} [data-alts-toggle]`);
        await page.click(`#match-item-${UNMATCHED} .match-alt-use`);
        await page.waitForFunction(index => matchedResults[index].match, WAIT, UNMATCHED);
        const picked = await page.evaluate(index => ({
            title: matchedResults[index].match.title, method: matchedResults[index].match_method,
            left: matchedResults[index].alternatives.length, ticked: selectedMatchIndices.has(index),
        }), UNMATCHED);
        check(picked.title === 'Closest' && picked.method === 'user_pick' && picked.left === 0 && picked.ticked,
              'an unmatched file offers its closest scene, and picking it matches and ticks the row', JSON.stringify(picked));

        await page.click(`#match-item-${TIED} .match-cb`);
        check(await selected(page) === [SETTLED, TIED, UNMATCHED].join(), 'ticking the tied row includes it', await selected(page));
        check(/1/.test(await uncertainNote(page)), 'and the header says one uncertain row is included', await uncertainNote(page));
        await page.click('#select-all-matches');
        const everything = await selected(page);
        check(everything === [SETTLED, TIED, SHARED_FINGERPRINT, MEDIUM, UNMATCHED].join(), 'Select all still takes every match', everything);
        check(/3/.test(await uncertainNote(page)), 'and counts three uncertain rows', await uncertainNote(page));

        const operations = await page.evaluate(async () => {
            action.value = 'test';
            window.requested = [];
            await renameFiles();
            const rename = window.requested.find(request => request.route.includes('/api/rename'));
            return rename ? rename.body.operations.map(operation => `${operation.scene_data.title}:${operation.disputed}`) : null;
        });
        check(operations && operations.sort().join() === 'Closest:false,Medium:false,Settled:false,Shared:true,Tied:false',
              'a rename marks the disputed row nobody decided on, not the one ticked by hand', String(operations));

        const nothingTicked = await page.evaluate(async () => {
            toggleSelectAllMatches(false);
            window.requested = [];
            await renameFiles();
            await writeSelectedNfos();
            return window.requested.map(request => request.route).join();
        });
        check(nothingTicked === '', 'with nothing ticked, neither a rename nor the NFO button does anything', nothingTicked);


        const strongest = await page.evaluate(() => {
            const row = reasons => ({ original: { path: '/synthetic/reasons.mp4', filename: 'reasons.mp4' },
                                      match: { id: 'r', title: 'Reasons' }, confidence: 100, coverage: 1, ...reasons });
            const noteOf = result => {
                matchedResults = [result];
                displayMatches(true);
                return document.querySelector('#match-item-0 .conf-review-reason')?.textContent || '';
            };
            return {
                episode: noteOf(row({ review_reasons: ['episode', 'runner_up'] })),
                fingerprint: noteOf(row({ review_reasons: ['episode'], match_method: 'fingerprint',
                                          fingerprint: { queried: ['PHASH'], candidates: 2, conflicts: [] } })),
                none: noteOf(row({ review_reasons: [] })),
                band: document.querySelector('#match-item-0 [data-band]').textContent,
            };
        });
        check(/part number/i.test(strongest.episode) && !/almost as well/.test(strongest.episode),
              'of two reasons the stronger one is shown: a different part number', strongest.episode);
        check(/fingerprint/i.test(strongest.fingerprint), 'two fingerprint hits come before either', strongest.fingerprint);
        check(strongest.none === '' && /100%/.test(strongest.band), 'a match with nothing against it shows only its score',
              strongest.band);

        const failedLookup = await page.evaluate(() => {
            matchedResults = [{ original: { path: '/synthetic/failed.mp4', filename: 'failed.mp4' }, match: null,
                                confidence: 0, lookup_error: 'network',
                                alternatives: [{ id: 'near', title: 'Near', performers: ['Avery Hart'] }] }];
            displayMatches(true);
            const card = document.getElementById('match-item-0');
            return { says: card.querySelector('[data-nomatch]').textContent,
                     retry: card.querySelector('[data-retry]') !== null,
                     offers: !card.querySelector('[data-alts-toggle]').hidden };
        });
        check(failedLookup.retry && failedLookup.offers && !/No match found/.test(failedLookup.says),
              'a lookup that failed part-way says so, offers a retry, and still lists what it found',
              JSON.stringify(failedLookup));
    } finally {
        await browser.close();
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — uncertain matches wait for a person, and bulk actions follow the ticks.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
