#!/usr/bin/env node
/**
 * Regression guard: picking an alternative shows "confirmed" only once it is saved.
 *
 *   node tools/match-confirm-check.js [path/to/match.js]
 *
 * No browser, no server: the real useAlternative runs against stubs. It used to
 * mark the pick confirmed at once and ignore the save, so a failed save left a
 * confirmed badge on something the server never recorded.
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(process.argv[2]
    || path.join(__dirname, '..', 'app', 'static', 'js', 'match.js'), 'utf8');

function extract(name) {
    const start = source.search(new RegExp(`(async )?function ${name}\\s*\\(`));
    let depth = 0;
    for (let index = source.indexOf('{', start); index < source.length; index++) {
        if (source[index] === '{') depth++;
        else if (source[index] === '}' && --depth === 0) return source.slice(start, index + 1);
    }
    throw new Error(`${name} not found`);
}

const settle = async () => { for (let i = 0; i < 10; i++) await new Promise(r => setImmediate(r)); };
const failures = [];
const check = (ok, label) => {
    console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${label}`);
    if (!ok) failures.push(label);
};

async function pick(answer) {
    const toasts = [];
    const sandbox = {
        matchedResults: [{ original: { oshash: '0123456789abcdef' }, match: { title: 'A' },
                           alternatives: [{ title: 'B', id: 'b' }], user_confirmed: false }],
        selectedMatchIndices: new Set(),
        displayMatches() {}, _redrawCard() {}, t: key => key, showToast: title => toasts.push(title),
        fetch: async () => { if (answer instanceof Error) throw answer; return answer; },
    };
    vm.createContext(sandbox);
    vm.runInContext(['_candidateAsSuggested', '_resetCandidateState', '_withLockedFields', 'useAlternative', '_confirmOnServer']
        .map(extract).join('\n\n'), sandbox);
    sandbox.useAlternative(0, 0);
    const before = sandbox.matchedResults[0].user_confirmed;
    await settle();
    return { before, after: sandbox.matchedResults[0].user_confirmed, toasts, row: sandbox.matchedResults[0] };
}

(async () => {
    let outcome = await pick({ ok: true });
    check(outcome.row.match.title === 'B', 'the pick is applied at once');
    check(outcome.before === false, 'but not shown as confirmed before the save');
    check(outcome.after === true, 'and confirmed once the server recorded it');
    for (const [name, answer] of [['a server error', { ok: false, statusText: 'Bad Request' }],
                                  ['a lost connection', new TypeError('Failed to fetch')]]) {
        outcome = await pick(answer);
        check(outcome.after === false, `after ${name} it is not shown as confirmed`);
        check(outcome.toasts.includes('match.confirm_failed_title'), `and ${name} is reported`);
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — a pick is shown as confirmed only once it is saved.');
})().catch((error) => { console.error('ERROR:', error.message); process.exit(1); });
