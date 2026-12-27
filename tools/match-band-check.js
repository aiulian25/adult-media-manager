#!/usr/bin/env node
/**
 * Regression guard: a match card's band agrees with the review filters (A09).
 *
 *   node tools/match-band-check.js
 *
 * A match on very little evidence (title and duration only) scored "High match
 * · 90%" on its card while the filters, and Select high-confidence, treated it as
 * needing review. Runs match.js's own functions in a sandbox; no browser, no server.
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'app', 'static', 'js', 'match.js'), 'utf8');

function extract(pattern) {
    const start = source.search(pattern);
    if (start < 0) throw new Error(`${pattern} not found in match.js`);
    const end = source.indexOf('\n', start);
    if (!source.slice(start, end).includes('{')) return source.slice(start, end + 1);   // a one-line constant
    let depth = 0;
    for (let index = source.indexOf('{', start); index < source.length; index++) {
        if (source[index] === '{') depth++;
        else if (source[index] === '}' && --depth === 0) return source.slice(start, index + 1);
    }
    throw new Error(`${pattern} has no end`);
}

const sandbox = { t: key => key };
vm.createContext(sandbox);
vm.runInContext([
    /const MATCH_REVIEW_COVERAGE_MIN = /, /const CONFIDENCE_HIGH_MIN = /, /const CONFIDENCE_MEDIUM_MIN = /,
    /const HIGH_BAND_CATEGORIES = /, /function _fingerprintNeedsReview\(/, /function _needsDecision\(/, /const RETRIEVED_BY_SCENE_ID = /, /function _isRecordedScene\(/,
    /function _isUndecided\(/, /function _awaitsRename\(/, /function _startsSelected\(/,
    /function _matchCategory\(/, /function _confidenceBand\(/, /function _cardBand\(/,
].map(extract).join('\n'), sandbox);

const failures = [];
const check = (ok, label, detail = '') => {
    console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? '  — ' + detail : ''}`);
    if (!ok) failures.push(label);
};
const card = result => ({ band: sandbox._cardBand(result).key, category: sandbox._matchCategory(result) });
const match = { title: 'In Vogue' };

const thin = card({ match, confidence: 90, coverage: 0.1, match_method: 'text' });
check(thin.band === 'medium' && thin.category === 'review',
      'a high score on title and duration alone is labelled Medium, like its category', JSON.stringify(thin));
const rich = card({ match, confidence: 90, coverage: 0.8, match_method: 'text' });
check(rich.band === 'high' && rich.category === 'high', 'a high score on enough evidence stays High', JSON.stringify(rich));
const confirmed = card({ match, confidence: 100, coverage: 0.1, user_confirmed: true });
check(confirmed.band === 'high', 'a match the user confirmed stays High', JSON.stringify(confirmed));
check(card({ match, confidence: 60, coverage: 0.8 }).band === 'medium', 'medium scores are unchanged');
check(card({ match, confidence: 30, coverage: 0.8 }).band === 'low', 'and so are low ones');

const disputed = { match, confidence: 97, coverage: 0.8, review_reasons: ['runner_up'] };
check(card(disputed).band === 'medium' && card(disputed).category === 'review',
      'a high score with a close runner-up is sent for review', JSON.stringify(card(disputed)));

const recorded = { match, confidence: 90, coverage: 0.1, ranking: { retrieved_by: 'scene_id' } };
check(card(recorded).category === 'high', 'a scene looked up by its recorded id is High on little evidence too',
      JSON.stringify(card(recorded)));
check(card({ ...recorded, confidence: 20, review_reasons: ['details'] }).category === 'review',
      'unless the file disagrees with it');

const samePeople = { match, confidence: 82.9, coverage: 1, review_reasons: ['title_date'] };
check(card(samePeople).band === 'medium' && card(samePeople).category === 'review',
      'the same cast and studio with an unrelated title years apart is not High', JSON.stringify(card(samePeople)));
check(!sandbox._startsSelected(samePeople), 'and starts unticked');
check(card({ ...samePeople, review_reasons: [] }).category === 'high', 'the same score with nothing against it is High');

const starts = result => sandbox._startsSelected(result);
check(starts({ match, confidence: 90, coverage: 0.8 }), 'a High match nothing speaks against starts ticked');
check(starts({ match, confidence: 100, user_confirmed: true }), 'so does an earlier decision');
check(!starts(disputed), 'a disputed match starts unticked');
check(!starts({ match, confidence: 60, coverage: 0.8 }), 'so does a Medium one');
check(!starts({ match, confidence: 95, match_method: 'fingerprint', fingerprint: { candidates: 2 } }),
      'and a fingerprint two scenes share');
check(!starts({ match: null }), 'and a file with no match');

check(sandbox._isUndecided(disputed), 'a disputed match is undecided until a person acts');
check(!sandbox._isUndecided({ ...disputed, approved: true }), 'ticking or accepting it decides it');
check(!sandbox._isUndecided({ ...disputed, user_confirmed: true }), 'and so does a confirmation');
check(!sandbox._isUndecided({ match, confidence: 60, coverage: 0.8 }), 'a plain Medium match was never disputed');

if (failures.length) {
    console.log(`\nFAILED (${failures.length})`);
    process.exit(1);
}
console.log('\nOK — card bands agree with the review filters.');
