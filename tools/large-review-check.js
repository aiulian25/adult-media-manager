#!/usr/bin/env node
/**
 * Regression guard: a review of thousands of rows names every row, redraws only
 * what changed, and is not serialized while nobody touches it.
 *
 *   AMM_URL=http://127.0.0.1:8931 CHROME_PATH=/usr/bin/google-chrome \
 *     node tools/large-review-check.js
 *
 * One request used to carry every row to an endpoint that answers 500, so rows
 * after the 500th never got an output name. Every change redrew every card and
 * asked for every name again, and the autosave serialized the whole review every
 * three seconds to learn that nothing had changed.
 */

const URL = process.env.AMM_URL || 'http://127.0.0.1:8000';
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';
const EXIT_SKIPPED = 77;
const WAIT = { timeout: 30000, polling: 100 };
const ROWS = 2000;
const BATCH = 500;
const SHOWN = 300;
const SETTLE_MS = 700;   // longer than the preview debounce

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
const settle = page => new Promise(resolve => setTimeout(resolve, SETTLE_MS));
const named = page => page.evaluate(() => matchedResults.filter(row => row._preview_name).length);
const allNamed = (page, count) => page.waitForFunction(
    expected => matchedResults.filter(row => row._preview_name).length === expected, WAIT, count).then(() => true, () => false);
const previewCalls = page => page.evaluate(() => window.previewCalls.splice(0));

(async () => {
    const browser = await puppeteer.launch({ executablePath: CHROME, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
    try {
        const page = await browser.newPage();
        await page.setViewport({ width: 1400, height: 900 });
        // The page saves on a timer of its own. The saving checks below call the
        // autosave themselves, so the timers are remembered here to be stopped first.
        await page.evaluateOnNewDocument(() => {
            const start = window.setInterval;
            window.startedTimers = [];
            window.setInterval = (run, delay, ...rest) => {
                const id = start(run, delay, ...rest);
                window.startedTimers.push({ id, delay });
                return id;
            };
        });
        await page.goto(URL, { waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => typeof displayMatches === 'function' && typeof _reviewAutosave === 'function');
        await page.evaluate(() => _i18nReady);

        await page.evaluate(rows => {
            const realFetch = window.fetch;
            window.previewCalls = [];
            window.fetch = (route, options = {}) => {
                if (String(route).includes('/api/preview-names')) {
                    window.previewCalls.push(JSON.parse(options.body).operations.map(operation => operation.scene_data.title));
                }
                return realFetch(route, options);
            };
            template.value = '{performer} - {scene} ({site})';
            scannedFiles = [];
            matchedResults = Array.from({ length: rows }, (_unused, number) => ({
                original: { path: `/synthetic/file-${number}.mp4`, filename: `file-${number}.mp4` },
                match: { id: `scene-${number}`, title: `Scene ${number}`, site: 'Aurora',
                         performers: ['Avery Hart', 'Blair Reed'], performer_genders: ['female', 'female'] },
                confidence: 96, coverage: 0.9,
                alternatives: [{ id: `other-${number}`, title: `Other ${number}`, site: 'Aurora', performers: ['Avery Hart'] }],
            }));
            displayMatches(true);
        }, ROWS);

        console.log('output names');
        check(await allNamed(page, ROWS), 'every row gets its output name', `${await named(page)} of ${ROWS}`);
        const names = await page.evaluate(() => [499, 500, 501, 1999].map(index => matchedResults[index]._preview_name));
        check(names.join('|') === [499, 500, 501, 1999].map(n => `Avery Hart - Scene ${n} (Aurora).mp4`).join('|'),
              'rows 500, 501 and 2,000 have their own names', names.join(' | '));
        const first = await previewCalls(page);
        check(first.length === ROWS / BATCH && first.every(batch => batch.length <= BATCH),
              'in requests of at most 500 rows', first.map(batch => batch.length).join());
        check(first[0].slice(0, SHOWN).every((title, index) => title === `Scene ${index}`),
              'the rows on screen are asked for first');

        console.log('changes that need no names');
        await page.click('#match-item-3 .match-cb');
        await page.click('#select-all-matches');
        await page.evaluate(() => selectHighConfidence());
        await settle(page);
        check((await previewCalls(page)).length === 0, 'selection changes ask for no names');

        console.log('one edit, one removal');
        await page.evaluate(() => {
            matchedResults[500].match = { ...matchedResults[500].match, title: 'Renamed' };
            displayMatches(false);
        });
        await page.waitForFunction(() => matchedResults[500]._preview_name === 'Avery Hart - Renamed (Aurora).mp4', WAIT);
        const afterEdit = await previewCalls(page);
        check(afterEdit.length === 1 && afterEdit[0].join() === 'Renamed', 'an edited row is the only one asked for again',
              afterEdit.map(batch => batch.length).join());
        const afterRemoval = await page.evaluate(async settleMs => {
            removeMatchedFile('/synthetic/file-10.mp4');
            await new Promise(resolve => setTimeout(resolve, settleMs));
            return { rows: matchedResults.length, now500: matchedResults[500]._preview_name,
                     shown10: document.querySelector('#match-item-10 [data-output-name]').textContent };
        }, SETTLE_MS);
        check(afterRemoval.rows === ROWS - 1 && afterRemoval.now500 === 'Avery Hart - Scene 501 (Aurora).mp4'
              && afterRemoval.shown10 === 'Avery Hart - Scene 11 (Aurora).mp4',
              'after a removal each row keeps its own name', JSON.stringify(afterRemoval));
        check((await previewCalls(page)).length === 0, 'and nothing is asked for again');

        console.log('a new template');
        await page.evaluate(() => {
            template.value = '{site} - {scene}';
            updateTemplatePreview();
            template.value = '{scene} [{site}]';
            updateTemplatePreview();
        });
        await page.waitForFunction(() => matchedResults.every(row => / \[Aurora\]\.mp4$/.test(row._preview_name || '')), WAIT)
            .then(() => check(true, 'the last template typed names every row'),
                  () => check(false, 'the last template typed names every row'));
        check(await page.evaluate(() => matchedResults[1998]._preview_name) === 'Scene 1999 [Aurora].mp4',
              'including the last one');
        await previewCalls(page);
        await page.evaluate(() => {
            template.value = '{scene} one';
            _fetchNamePreviews();
            template.value = '{scene} two';
            return _fetchNamePreviews();
        });
        const overtaken = await previewCalls(page);
        check(overtaken.length === 1 + Math.ceil((ROWS - 1) / BATCH), 'a request overtaken by a newer one stops asking',
              `${overtaken.length} requests`);
        check(await page.evaluate(() => matchedResults.every(row => / two\.mp4$/.test(row._preview_name))),
              'and only the newer names are shown');

        console.log('a reordered list, a long list, a server that answers fewer');
        const reordered = await page.evaluate(async settleMs => {
            const last = matchedResults[matchedResults.length - 1];
            matchedResults = [...matchedResults].reverse();
            displayMatches(false);
            await new Promise(resolve => setTimeout(resolve, settleMs));
            return { first: matchedResults[0] === last, name: matchedResults[0]._preview_name,
                     shown: document.querySelector('#match-item-0 [data-output-name]').textContent };
        }, SETTLE_MS);
        check(reordered.first && reordered.shown === reordered.name && /^Scene 1999 /.test(reordered.name),
              'after the list is reordered each row still shows its own name', JSON.stringify(reordered));
        check((await previewCalls(page)).length === 0, 'and reordering asks for no names');

        const inView = await page.evaluate(async () => {
            document.getElementById('match-show-all').click();
            const far = matchedResults.length - 5;
            // Build more cards than one request names, as a long scroll through the list would.
            [...document.querySelectorAll('.match-placeholder')].slice(0, 600).forEach(_buildWaitingCard);
            document.getElementById(`match-item-${far}`).scrollIntoView({ block: 'center' });
            _buildWaitingCard(document.getElementById(`match-item-${far}`));
            const title = matchedResults[far].match.title;
            window.previewCalls = [];
            template.value = '{scene} three';
            await _fetchNamePreviews();
            window.scrollTo(0, 0);
            return { title, firstBatchHasIt: window.previewCalls[0].includes(title), batches: window.previewCalls.length };
        });
        check(inView.firstBatchHasIt, 'with more cards built than one request names, the rows in view are asked for first',
              `${inView.title} in the first of ${inView.batches} requests`);
        // Cards built while scrolling ask for their names a moment later; let that pass
        // so it does not overtake the request the next check makes.
        await settle(page);
        await previewCalls(page);

        const shortAnswers = await page.evaluate(async answered => {
            const wrapped = window.fetch;
            window.fetch = async (route, options = {}) => {
                const response = await wrapped(route, options);
                if (!String(route).includes('/api/preview-names')) return response;
                const body = await response.json();
                return { ok: true, json: async () => ({ names: body.names.slice(0, answered), same: body.same.slice(0, answered) }) };
            };
            window.previewCalls = [];
            template.value = '{scene} four';
            await _fetchNamePreviews();
            window.fetch = wrapped;
            return { named: matchedResults.filter(row => / four\.mp4$/.test(row._preview_name || '')).length,
                     rows: matchedResults.length, requests: window.previewCalls.length };
        }, 200);
        check(shortAnswers.named === shortAnswers.rows, 'a server that answers fewer rows than it was sent still names every row',
              `${shortAnswers.named} of ${shortAnswers.rows} in ${shortAnswers.requests} requests`);
        const none = await page.evaluate(async () => {
            const wrapped = window.fetch;
            let requests = 0;
            window.fetch = async (route, options = {}) => {
                if (!String(route).includes('/api/preview-names')) return wrapped(route, options);
                requests++;
                return { ok: true, json: async () => ({ names: [], same: [] }) };
            };
            template.value = '{scene} five';
            await _fetchNamePreviews();
            window.fetch = wrapped;
            return requests;
        });
        check(none === 1, 'a server that names nothing is asked once, not over and over', `${none} requests`);

        const filtered = await page.evaluate(async () => {
            matchedResults = [...matchedResults].reverse();
            _matchListExpanded = false;
            const confirmedFrom = 1500;
            matchedResults.slice(confirmedFrom).forEach(row => { row.user_confirmed = true; });
            matchFilter = 'confirmed';
            displayMatches(false);
            window.previewCalls = [];
            template.value = '{scene} six';
            await _fetchNamePreviews();
            const firstShown = matchedResults[confirmedFrom].match.title;
            const asked = window.previewCalls[0] || [];
            matchedResults.forEach(row => { delete row.user_confirmed; });
            matchFilter = 'all';
            displayMatches(false);
            return { firstShown, askedFirst: asked.includes(firstShown) };
        });
        check(filtered.askedFirst, 'under a filter, the cards it shows are asked for before the hidden rows', filtered.firstShown);
        await settle(page);
        await settle(page);
        await previewCalls(page);

        console.log('cards');
        const kept = await page.evaluate(async settleMs => {
            const mark = index => { document.getElementById(`match-item-${index}`).dataset.mark = 'kept'; };
            [3, 5].forEach(mark);
            window.scrollTo(0, 600);
            _movePerformerTo(3, 0, 1);
            await new Promise(resolve => setTimeout(resolve, settleMs));
            return { edited: document.getElementById('match-item-3').dataset.mark || '',
                     neighbour: document.getElementById('match-item-5').dataset.mark || '',
                     order: matchedResults[3].match.performers.join(), scroll: window.scrollY,
                     name: document.querySelector('#match-item-3 [data-output-name]').textContent };
        }, SETTLE_MS);
        check(kept.neighbour === 'kept' && kept.edited === '' && kept.order === 'Blair Reed,Avery Hart',
              'an edit redraws its own card and leaves the others', JSON.stringify(kept));
        check(kept.scroll === 600, 'without moving the page', String(kept.scroll));
        check(/^Scene 3 /.test(kept.name), 'and its output name is shown again', kept.name);
        const editCalls = await previewCalls(page);
        check(editCalls.length === 1 && editCalls[0].length === 1, 'asking for that one name', editCalls.map(b => b.length).join());

        const arrived = await page.evaluate(() => {
            const open = document.querySelector('#match-item-5 [data-alts-toggle]');
            open.click();
            const before = { cards: document.querySelectorAll('.match-item').length,
                             more: document.querySelector('.show-all-btn').textContent };
            _matchArrivals = [{ original: { path: '/synthetic/late.mp4', filename: 'late.mp4' },
                                match: { id: 'late', title: 'Late', site: 'Aurora', performers: ['Avery Hart'] },
                                confidence: 96, coverage: 0.9 }];
            _renderLiveMatches();
            return { before, cards: document.querySelectorAll('.match-item').length,
                     more: document.querySelector('.show-all-btn').textContent,
                     neighbour: document.getElementById('match-item-5').dataset.mark || '',
                     open: !document.querySelector('#match-item-5 [data-alts]').hidden,
                     total: document.querySelector('.selection-header h3').textContent };
        });
        check(arrived.neighbour === 'kept' && arrived.open, 'a result arriving leaves the cards and an open list alone',
              JSON.stringify({ neighbour: arrived.neighbour, open: arrived.open }));
        check(arrived.cards === arrived.before.cards && arrived.more !== arrived.before.more,
              'past the first 300 it is counted under Show all, not drawn', `${arrived.before.more} → ${arrived.more}`);
        check(arrived.total.includes(String(ROWS)), 'and the header counts it', arrived.total.replace(/\s+/g, ' '));

        const appended = await page.evaluate(() => {
            matchedResults = matchedResults.slice(0, 5);
            selectedMatchIndices = new Set();
            displayMatches(false);
            document.getElementById('match-item-2').dataset.mark = 'kept';
            _matchArrivals = [{ original: { path: '/synthetic/next.mp4', filename: 'next.mp4' },
                                match: { id: 'next', title: 'Next', site: 'Aurora', performers: ['Avery Hart'] },
                                confidence: 96, coverage: 0.9 }];
            _renderLiveMatches();
            return { cards: document.querySelectorAll('.match-item').length,
                     kept: document.getElementById('match-item-2').dataset.mark || '',
                     last: document.querySelector('#match-item-5 [data-title]')?.textContent || '',
                     ticked: selectedMatchIndices.has(5) && document.querySelector('#match-item-5 .match-cb').checked };
        });
        check(appended.cards === 6 && appended.kept === 'kept' && appended.last === 'Next' && appended.ticked,
              'on a short list the new card is added after the others', JSON.stringify(appended));

        console.log('keyboard review and a fully expanded list');
        await page.evaluate(rows => {
            const file = number => ({ path: `/synthetic/file-${number}.mp4`, filename: `file-${number}.mp4` });
            matchedResults = Array.from({ length: rows }, (_unused, number) => ({
                original: file(number), confidence: 96, coverage: 0.9,
                match: { id: `scene-${number}`, title: `Scene ${number}`, site: 'Aurora', performers: ['Avery Hart', 'Blair Reed'] },
            }));
            _matchListExpanded = false;
            displayMatches(true);
        }, ROWS);
        const realCards = page => page.evaluate(() => document.querySelectorAll('.match-item:not(.match-placeholder)').length);

        const decided = await page.evaluate(() => {
            [5, 7].forEach(index => { document.getElementById(`match-item-${index}`).dataset.mark = 'kept'; });
            _showCard(document.getElementById('match-item-6'));
            window.previewCalls = [];
            _decide(_commandContext(), 'reject');
            const current = document.querySelector('.is-current');
            return { before: document.getElementById('match-item-5').dataset.mark || '',
                     after: document.getElementById('match-item-7').dataset.mark || '',
                     current: current && current.id, focused: document.activeElement && document.activeElement.id,
                     left: !selectedMatchIndices.has(6),
                     dimmed: document.getElementById('match-item-6').classList.contains('unselected') };
        });
        check(decided.before === 'kept' && decided.after === 'kept', 'a decision by key leaves the other cards as they are',
              JSON.stringify(decided));
        check(decided.left && decided.dimmed && decided.current === 'match-item-7' && decided.focused === 'match-item-7',
              'the decided card shows it, and the review moves on to the next', JSON.stringify(decided));

        const marker = await page.evaluate(() => {
            _showCard(document.getElementById('match-item-3'));
            _movePerformerTo(3, 0, 1);
            const card = document.getElementById('match-item-3');
            return { current: card.classList.contains('is-current'), aria: card.getAttribute('aria-current'),
                     focused: document.activeElement === card };
        });
        check(marker.current && marker.aria === 'true' && marker.focused,
              'a card redrawn in place is still the current one, and still focused', JSON.stringify(marker));

        await page.click('#match-show-all');
        const expanded = await page.evaluate(() => ({
            listed: document.querySelectorAll('.match-item').length,
            real: document.querySelectorAll('.match-item:not(.match-placeholder)').length,
            waitingText: document.getElementById('match-item-1500').textContent,
        }));
        check(expanded.listed === ROWS && expanded.real <= SHOWN + 50,
              'Show all lists every row but builds only the cards near the screen', JSON.stringify(expanded));
        check(/file-1500\.mp4/.test(expanded.waitingText), 'a row not built yet still carries its file name, so it can be found');

        await page.evaluate(() => document.getElementById('match-item-1500').scrollIntoView({ block: 'center' }));
        const built = await page.waitForFunction(
            () => !document.getElementById('match-item-1500').classList.contains('match-placeholder'), WAIT).then(() => true, () => false);
        check(built, 'scrolling to a row builds its card');
        const afterScroll = await page.evaluate(() => ({
            title: document.querySelector('#match-item-1500 [data-title]')?.textContent || '',
            name: document.querySelector('#match-item-1500 [data-output-name]')?.textContent || '',
            ticked: document.querySelector('#match-item-1500 .match-cb')?.checked,
            real: document.querySelectorAll('.match-item:not(.match-placeholder)').length,
        }));
        check(afterScroll.title === 'Scene 1500' && afterScroll.ticked === true && afterScroll.real < ROWS / 2,
              'it is the full card, ticked as the selection says, and the far rows are still not built', JSON.stringify(afterScroll));

        const selectedLater = await page.evaluate(async () => {
            toggleSelectAllMatches(false);
            document.getElementById('match-item-900').scrollIntoView({ block: 'center' });
            await new Promise(resolve => setTimeout(resolve, 400));
            const box = document.querySelector('#match-item-900 .match-cb');
            return box && { ticked: box.checked, dimmed: document.getElementById('match-item-900').classList.contains('unselected') };
        });
        check(selectedLater && selectedLater.ticked === false && selectedLater.dimmed,
              'a card built after the selection changed shows the selection as it is now', JSON.stringify(selectedLater));

        const byKey = await page.evaluate(() => {
            const waiting = document.getElementById('match-item-1900');
            const wasWaiting = waiting.classList.contains('match-placeholder');
            _showCard(waiting);
            const card = document.getElementById('match-item-1900');
            return { wasWaiting, built: !card.classList.contains('match-placeholder'),
                     current: card.classList.contains('is-current'), title: card.querySelector('[data-title]')?.textContent || '' };
        });
        check(byKey.wasWaiting && byKey.built && byKey.current && byKey.title === 'Scene 1900',
              'moving to a row by key builds its card and makes it the current one', JSON.stringify(byKey));

        const redrawn = await page.evaluate(async () => {
            const started = performance.now();
            setMatchFilter('high');
            setMatchFilter('all');
            const took = performance.now() - started;
            return { took: Math.round(took), listed: document.querySelectorAll('.match-item').length,
                     real: document.querySelectorAll('.match-item:not(.match-placeholder)').length };
        });
        check(redrawn.listed === ROWS && redrawn.real <= SHOWN,
              'a redraw of the expanded list builds the first cards again, not all of them', JSON.stringify(redrawn));
        await page.evaluate(() => { window.scrollTo(0, 0); _matchListExpanded = false; displayMatches(true); });
        await settle(page);

        console.log('saving');
        const saving = await page.evaluate(async () => {
            const real = _reviewJson;
            let serialized = 0;
            _reviewJson = state => { serialized++; return real(state); };
            const puts = [];
            const realFetch = window.fetch;
            let release = null;
            window.fetch = async (route, options = {}) => {
                const isSave = String(route).includes('/api/review-sessions/') && options.method === 'PUT';
                if (isSave) {
                    puts.push(JSON.parse(options.body).state.selected_matches.length);
                    if (release) await release;
                }
                return realFetch(route, options);
            };
            window.startedTimers.filter(timer => timer.delay === REVIEW_AUTOSAVE_MS)
                .forEach(timer => clearInterval(timer.id));
            while (_reviewSaving) await new Promise(resolve => setTimeout(resolve, 20));
            // The autosave waits for editing to pause; the checks say when it has.
            const paused = () => { reviewEditedAt = Date.now() - REVIEW_QUIET_MS; };
            const tick = async () => { paused(); await _reviewAutosave(); };
            const click = index => document.querySelector(`#match-item-${index} .match-cb`).click();

            click(4);
            await tick();
            const first = { id: _review && _review.id, serialized };
            for (let turn = 0; turn < 5; turn++) await tick();
            const idle = serialized - first.serialized;

            const savesBefore = puts.length;
            click(1);
            await tick();
            const afterEdit = { serialized: serialized - first.serialized, saves: puts.length - savesBefore };
            for (let turn = 0; turn < 3; turn++) await tick();
            const idleAgain = serialized - first.serialized - afterEdit.serialized;

            // Editing that has not paused is not saved yet, however often the timer fires...
            const beforeBurst = { serialized, saves: puts.length };
            click(5);
            for (let turn = 0; turn < 4; turn++) await _reviewAutosave();
            const duringBurst = { serialized: serialized - beforeBurst.serialized, saves: puts.length - beforeBurst.saves };
            await tick();
            const afterPause = puts.length - beforeBurst.saves;
            // ...unless it goes on for too long.
            click(6);
            _reviewUnsavedSince = Date.now() - REVIEW_MAX_WAIT_MS;
            const beforeLong = puts.length;
            await _reviewAutosave();
            const duringLongEditing = puts.length - beforeLong;

            let finish;
            release = new Promise(resolve => { finish = resolve; });
            const savesBeforeSlow = puts.length;
            click(2);
            paused();
            const slowSave = _reviewAutosave();
            click(3);
            finish();
            await slowSave;
            release = null;
            await tick();
            const slow = puts.slice(savesBeforeSlow);
            const ticked = selectedMatchIndices.size;
            for (let turn = 0; turn < 3; turn++) await tick();
            const quiet = puts.length === savesBeforeSlow + slow.length;

            // A rename takes its rows out of the review when the server answers: no click, no redraw.
            const rowsBefore = matchedResults.length;
            const renamed = matchedResults[0].original.path;
            const bodies = [];
            const counting = window.fetch;
            window.fetch = async (route, options = {}) => {
                if (String(route).includes('/api/review-sessions/') && options.method === 'PUT') {
                    bodies.push(JSON.parse(options.body).state.matched_results.length);
                }
                return counting(route, options);
            };
            _applyRenameResults([{ success: true, old_path: renamed }], null);
            await tick();
            window.fetch = counting;
            const afterRename = { rows: matchedResults.length, saved: bodies[bodies.length - 1], rowsBefore };

            const id = _review.id;
            _reviewDetach();
            await realFetch(`/api/review-sessions/${id}`, { method: 'DELETE' });
            return { first, idle, afterEdit, idleAgain, duringBurst, afterPause, duringLongEditing, slow, ticked, quiet, afterRename };
        });
        check(!!saving.first.id && saving.first.serialized === 1, 'a review with changes is saved', JSON.stringify(saving.first));
        check(saving.idle === 0, 'an untouched review is not serialized again', String(saving.idle));
        check(saving.afterEdit.serialized === 1 && saving.afterEdit.saves === 1, 'a change is saved once',
              JSON.stringify(saving.afterEdit));
        check(saving.idleAgain === 0, 'and then it is quiet again', String(saving.idleAgain));
        check(saving.duringBurst.serialized === 0 && saving.duringBurst.saves === 0,
              'while editing goes on, nothing is serialized or saved', JSON.stringify(saving.duringBurst));
        check(saving.afterPause === 1, 'once it pauses, the change is saved', String(saving.afterPause));
        check(saving.duringLongEditing === 1, 'editing that never pauses is still saved after a while', String(saving.duringLongEditing));
        check(saving.slow.length === 2 && saving.slow[1] === saving.ticked && Math.abs(saving.slow[0] - saving.ticked) === 1 && saving.quiet,
              'a change made while a save is under way is saved by the next one', `${saving.slow.join()} of ${saving.ticked}`);
        check(saving.afterRename.rows === saving.afterRename.rowsBefore - 1 && saving.afterRename.saved === saving.afterRename.rows,
              'rows a rename took out of the review are gone from the saved review too', JSON.stringify(saving.afterRename));
    } finally {
        await browser.close();
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — every row is named, only changed cards are redrawn, and an idle review costs nothing.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
