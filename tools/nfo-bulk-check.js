#!/usr/bin/env node
/**
 * Regression guard: Write selected NFOs counts confirmed writes, not attempts,
 * and writes only the ticked rows.
 *
 *   node tools/nfo-bulk-check.js
 *
 * No browser, no server: the real writeSelectedNfos is extracted from match.js and run
 * against stubs. It used to add to its count on HTTP errors and disconnects, then
 * report "All NFOs Written" whatever happened.
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(
    path.join(__dirname, '..', 'app', 'static', 'js', 'match.js'), 'utf8');

function extract(name) {
    const asynchronous = source.indexOf(`async function ${name}(`);
    const start = asynchronous >= 0 ? asynchronous : source.indexOf(`function ${name}(`);
    if (start < 0) throw new Error(`${name} not found`);
    let depth = 0;
    let index = source.indexOf('{', start);
    for (; index < source.length; index++) {
        if (source[index] === '{') depth++;
        if (source[index] === '}' && --depth === 0) break;
    }
    return source.slice(start, index + 1);
}

const failures = [];
const check = (ok, label, detail = '') => {
    console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? ` — ${detail}` : ''}`);
    if (!ok) failures.push(label);
};

const OK_RESPONSE = { ok: true, json: async () => ({ success: true }) };
const REFUSED_RESPONSE = { ok: false, statusText: 'Conflict', json: async () => ({ detail: 'refused' }) };
const BROKEN_RESPONSE = { ok: false, statusText: 'Bad Gateway', json: async () => { throw new Error('not JSON'); } };

async function run(behaviours, selected = behaviours.map((_, i) => i)) {
    const elements = {};
    const element = id => (elements[id] = elements[id] || { style: {}, classList: { add() {} }, setAttribute() {} });
    const statuses = [];
    let call = 0;
    const written = [];
    const sandbox = {
        selectedMatchIndices: new Set(selected),
        matchedResults: behaviours.map((_, i) => ({ match: { title: `t${i}` }, original: { path: `/m/${i}.mp4` } })),
        document: { getElementById: element },
        progressFill: { style: {} },
        statusBar: { classList: { add() {} } },
        showStatus: (message, kind) => statuses.push({ message, kind }),
        t: (key, values) => `${key}:${JSON.stringify(values || {})}`,
        setTimeout: () => 0,
        fetch: async (_route, request) => {
            written.push(JSON.parse(request.body).file_path);
            const behaviour = behaviours[call++];
            if (behaviour instanceof Error) throw behaviour;
            return behaviour;
        },
    };
    vm.createContext(sandbox);
    vm.runInContext([extract('_setNfoButton'), extract('writeSelectedNfos')].join('\n'), sandbox);
    await sandbox.writeSelectedNfos();
    return { elements, written, last: statuses[statuses.length - 1] };
}

(async () => {
    console.log('selection');
    const ticked = await run([OK_RESPONSE, OK_RESPONSE, OK_RESPONSE], [2, 0]);
    check(ticked.written.join() === '/m/0.mp4,/m/2.mp4', 'only the ticked rows are written, in list order', ticked.written.join());
    const none = await run([OK_RESPONSE], []);
    check(none.written.length === 0, 'nothing ticked writes nothing');

    console.log('all failed');
    const allFailed = await run([REFUSED_RESPONSE, new TypeError('Failed to fetch'), BROKEN_RESPONSE]);
    check(allFailed.last.kind === 'error', 'an all-failed batch reports an error', allFailed.last.message);
    check(allFailed.last.message.includes('"written":0'), 'it counts zero written');
    check(allFailed.last.message.includes('"failed":3'), 'it counts three failed');
    check(allFailed.last.message.includes('refused'), 'it gives a reason');
    check(!allFailed.elements['write-all-nfo-btn'].textContent.includes('match.nfo_all_written'), 'the button does not claim success');
    check(allFailed.elements['write-all-nfo-btn'].disabled === false, 'bulk retry stays available');
    check(allFailed.elements['nfo-btn-0'].disabled === false, 'each failed row stays retryable');

    console.log('mixed');
    const mixed = await run([OK_RESPONSE, REFUSED_RESPONSE, OK_RESPONSE]);
    check(mixed.last.message.includes('"written":2') && mixed.last.message.includes('"failed":1'), 'it counts 2 written and 1 failed', mixed.last.message);
    check(mixed.elements['nfo-btn-0'].disabled === true, 'a written row is finished');
    check(mixed.elements['nfo-btn-1'].disabled === false, 'the failed row stays retryable');

    console.log('all written');
    const allWritten = await run([OK_RESPONSE, OK_RESPONSE]);
    check(allWritten.last.kind === 'success', 'a clean batch reports success', allWritten.last.message);
    check(allWritten.elements['write-all-nfo-btn'].textContent.includes('match.nfo_all_written'), 'and says so on the button');

    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — only confirmed NFO writes are counted.');
})().catch((error) => { console.error('ERROR:', error.message); process.exit(1); });
