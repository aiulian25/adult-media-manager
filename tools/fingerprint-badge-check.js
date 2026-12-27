#!/usr/bin/env node
/**
 * Regression guard: a fingerprint badge and the bulk selector follow the evidence.
 *
 *   node tools/fingerprint-badge-check.js [path/to/match.js]
 *
 * No browser, no server: the real badge, category and "select high confidence"
 * functions run against stub rows. Every fingerprint hit used to be "Verified",
 * "near-certain" and bulk-selected, even when several scenes shared it.
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(process.argv[2]
    || path.join(__dirname, '..', 'app', 'static', 'js', 'match.js'), 'utf8');
const locale = JSON.parse(fs.readFileSync(
    path.join(__dirname, '..', 'app', 'static', 'locales', 'en.json'), 'utf8'));

function extract(name) {
    const start = source.search(new RegExp(`function ${name}\\s*\\(`));
    if (start < 0) return '';
    let depth = 0;
    for (let index = source.indexOf('{', start); index < source.length; index++) {
        if (source[index] === '{') depth++;
        else if (source[index] === '}' && --depth === 0) return source.slice(start, index + 1);
    }
    return '';
}

const sandbox = {
    t: (key, values = {}) => (locale[key] || key).replace(/\{(\w+)\}/g, (_, name) => values[name] ?? ''),
    escapeHtml: s => String(s),
    MATCH_REVIEW_COVERAGE_MIN: 0.5,
    CONFIDENCE_HIGH_MIN: 80,
    matchedResults: [], selectedMatchIndices: new Set(), displayMatches() {}, showToast() {},
    resultsContainer: { querySelectorAll: () => [] }, _updateMatchUI() {},
    RETRIEVED_BY_SCENE_ID: 'scene_id', FINGERPRINT_OSHASH: 'OSHASH', FINGERPRINT_PHASH: 'PHASH',
};
vm.createContext(sandbox);
vm.runInContext(['_matchBadge', '_isPerceptualHit', '_fingerprintBadge', '_fingerprintNeedsReview', '_needsDecision', '_isRecordedScene',
                 '_matchCategory',
                 '_awaitsRename', 'selectHighConfidence'].map(extract).join('\n\n')
                + '\nthis.selected = () => selectedMatchIndices;', sandbox);

const failures = [];
const check = (ok, label, detail = '') => {
    console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? ` — ${detail}` : ''}`);
    if (!ok) failures.push(label);
};
// What a person reads: the label and tooltip, not the CSS class names.
const shown = html => (html.match(/title="([^"]*)"/) || [, ''])[1];
const row = fingerprint => ({ match: { id: 's' }, confidence: 92, match_method: 'fingerprint', fingerprint });

const phashOnly = sandbox._matchBadge(row({ queried: ['PHASH'], candidates: 1, conflicts: [] }));
check(/Perceptual match/.test(phashOnly), 'a pHash lookup is called a perceptual match', phashOnly);
check(!/verified|exact|near-certain|identical/i.test(shown(phashOnly)), 'and claims no identity', shown(phashOnly));
const oshashOnly = sandbox._matchBadge(row({ queried: ['OSHASH'], candidates: 1, conflicts: [] }));
check(/Fingerprint hit/.test(oshashOnly) && !/verified|exact|near-certain/i.test(shown(oshashOnly)),
      'an OSHash hit is a fingerprint hit', shown(oshashOnly));
const both = { queried: ['OSHASH', 'PHASH'], candidates: 1, conflicts: [] };
check(/Fingerprint hit/.test(sandbox._matchBadge(row({ ...both, matched: ['OSHASH'], phash_distance: 5 }))),
      'both hashes sent and the file hash matched: a fingerprint hit, not a perceptual one');
check(/Fingerprint hit/.test(sandbox._matchBadge(row({ ...both, matched: ['OSHASH', 'PHASH'], phash_distance: 0 }))),
      'both matched: still a fingerprint hit');
check(/Perceptual match/.test(sandbox._matchBadge(row({ ...both, matched: ['PHASH'], phash_distance: 3 }))),
      'both sent and only the perceptual hash matched: a perceptual match');
check(/Perceptual match/.test(sandbox._matchBadge(row({ ...both, matched: [], phash_distance: null }))),
      'when the provider did not say which matched, the badge goes by what was sent');
const several = row({ queried: ['OSHASH'], candidates: 3, conflicts: [] });
check(/Several fingerprint hits/.test(sandbox._matchBadge(several)), 'several scenes are shown as such');
const conflicting = row({ queried: ['OSHASH'], candidates: 1, conflicts: ['duration'] });
check(/details differ/.test(sandbox._matchBadge(conflicting)) && /duration/.test(sandbox._matchBadge(conflicting)),
      'a conflict names what differs');
const legacy = row(undefined);
check(/Fingerprint hit/.test(sandbox._matchBadge(legacy)), 'an older result gets the plain label');

const clean = row({ queried: ['OSHASH'], candidates: 1, conflicts: [] });
check(sandbox._matchCategory(clean) === 'high', 'a single uncontested hit is high');
check(sandbox._matchCategory(several) === 'review', 'several scenes go to review');
check(sandbox._matchCategory(conflicting) === 'review', 'a conflict goes to review');
const cachedAmbiguous = { ...several, match_method: 'cache', cached: true };
check(sandbox._matchCategory(cachedAmbiguous) === 'review', 'and stays in review when cached');

sandbox.matchedResults.push(clean, several, conflicting, cachedAmbiguous);
sandbox.selectHighConfidence();
check([...sandbox.selected()].join() === '0', 'select high confidence picks only the uncontested hit',
      [...sandbox.selected()].join());

if (failures.length) {
    console.log(`\nFAILED (${failures.length})`);
    process.exit(1);
}
console.log('\nOK — fingerprint labels and selection follow the evidence.');
