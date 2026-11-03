#!/usr/bin/env node
/**
 * Regression guard for performer drag-reordering.
 *
 *   node tools/performer-reorder-check.js
 *
 * Exit 0 = pass, 1 = fail. Pure logic: no browser, no server, no puppeteer —
 * the two functions under test are extracted from app/static/js/core.js and
 * evaluated directly, so this runs anywhere node does.
 *
 * Why this file exists
 * --------------------
 * Drag reordering added a second entry point to an edit the ◀ ▶ arrows already
 * performed, and the two must stay the same edit. Two things can silently rot:
 *
 *   1. `arrayMove` semantics. Arrows SWAP adjacent entries; a drag MOVES an
 *      entry to an arbitrary index. Those agree only for adjacent positions —
 *      which is exactly why _movePerformer can delegate to _movePerformerTo.
 *      If arrayMove ever became a swap, dragging a name from the front to the
 *      back would silently displace the wrong performer, and {performer} in
 *      every rename would resolve to it.
 *   2. `_reorderTargetAt` midpoint maths. The chip strip WRAPS (flex-wrap), so
 *      a naive left-to-right scan puts the chip on the wrong row. The row test
 *      has to win before the horizontal midpoint test.
 *
 * The gender array riding along with the names is asserted here too: names and
 * performer_genders are moved by separate arrayMove calls in match.js, and a
 * drift between them relabels the ♀/♂ glyphs on every card.
 */

const fs = require('fs');
const path = require('path');

const CORE = path.join(__dirname, '..', 'app', 'static', 'js', 'core.js');
const src = fs.readFileSync(CORE, 'utf8');

// Extract the two pure functions from the real source, so this test cannot
// drift from the shipped implementation the way a copy-paste would.
function extract(name) {
    const start = src.indexOf(`function ${name}(`);
    if (start < 0) throw new Error(`${name} not found in core.js`);
    let depth = 0, i = src.indexOf('{', start);
    for (let j = i; j < src.length; j++) {
        if (src[j] === '{') depth++;
        else if (src[j] === '}' && --depth === 0) {
            return src.slice(start, j + 1);
        }
    }
    throw new Error(`${name}: unbalanced braces`);
}

const { arrayMove, _reorderTargetAt } = new Function(
    `${extract('arrayMove')}\n${extract('_reorderTargetAt')}\n` +
    'return { arrayMove, _reorderTargetAt };')();

const failures = [];
const check = (ok, label, detail = '') => {
    console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? '  — ' + detail : ''}`);
    if (!ok) failures.push(label);
};
const eq = (a, b) => JSON.stringify(a) === JSON.stringify(b);

console.log('arrayMove — drag semantics');
const names = ['Ada', 'Bea', 'Cy', 'Dee'];

check(eq(arrayMove(names, 0, 3), ['Bea', 'Cy', 'Dee', 'Ada']),
      'front to back shifts the rest left (a swap would give Dee,Bea,Cy,Ada)',
      JSON.stringify(arrayMove(names, 0, 3)));
check(eq(arrayMove(names, 3, 0), ['Dee', 'Ada', 'Bea', 'Cy']),
      'back to front shifts the rest right', JSON.stringify(arrayMove(names, 3, 0)));
check(eq(arrayMove(names, 1, 2), ['Ada', 'Cy', 'Bea', 'Dee']),
      'adjacent move IS the arrows\' swap — the two entry points agree',
      JSON.stringify(arrayMove(names, 1, 2)));
check(eq(arrayMove(names, 2, 2), names), 'moving onto itself changes nothing');
check(eq(names, ['Ada', 'Bea', 'Cy', 'Dee']),
      'the source array is never mutated (callers swap the reference)');
check(arrayMove(names, 0, 1) !== names, 'a NEW array is returned');

console.log('\narrayMove — names and genders stay in lockstep');
const genders = ['female', 'male', 'female', 'male'];
for (const [from, to] of [[0, 3], [3, 0], [1, 2], [2, 0]]) {
    const movedNames = arrayMove(names, from, to);
    const movedGenders = arrayMove(genders, from, to);
    const paired = movedNames.every((n, i) =>
        movedGenders[i] === genders[names.indexOf(n)]);
    check(paired, `每 name keeps its own gender after ${from}→${to}`
          .replace('每', 'each'), `${movedNames} / ${movedGenders}`);
}

console.log('\n_reorderTargetAt — one row');
// Four 100px-wide chips at y 0..20, laid out left to right with no gaps.
const row = [0, 100, 200, 300].map((left, i) => ({
    id: i,
    getBoundingClientRect: () => ({ left, right: left + 100, width: 100,
                                    top: 0, bottom: 20 }),
}));
const idOf = (el) => (el === null ? 'append' : el.id);

check(idOf(_reorderTargetAt(row, row[3], 10, 10)) === 0,
      'pointer left of chip 0 inserts before chip 0');
check(idOf(_reorderTargetAt(row, row[0], 260, 10)) === 3,
      'pointer past chip 2 midpoint inserts before chip 3',
      String(idOf(_reorderTargetAt(row, row[0], 260, 10))));
check(idOf(_reorderTargetAt(row, row[0], 390, 10)) === 'append',
      'pointer past the last midpoint appends');
check(idOf(_reorderTargetAt(row, row[1], 150, 10)) === 2,
      'the dragged chip is skipped, not measured against itself',
      String(idOf(_reorderTargetAt(row, row[1], 150, 10))));

console.log('\n_reorderTargetAt — wrapped strip (the flex-wrap case)');
// Two rows: chips 0,1 on row one (y 0..20), chips 2,3 on row two (y 30..50).
const wrapped = [
    { id: 0, top: 0,  left: 0 },   { id: 1, top: 0,  left: 100 },
    { id: 2, top: 30, left: 0 },   { id: 3, top: 30, left: 100 },
].map(c => ({
    id: c.id,
    getBoundingClientRect: () => ({ left: c.left, right: c.left + 100, width: 100,
                                    top: c.top, bottom: c.top + 20 }),
}));

// Past the last chip of row one the drop belongs at the END of that row —
// which is "before the first chip of row two". The row test (y < top) is what
// produces this; a pure left-to-right midpoint scan would run on to row two.
check(idOf(_reorderTargetAt(wrapped, wrapped[3], 400, 10)) === 2,
      'far right of row one lands at the end of row one, not inside row two',
      String(idOf(_reorderTargetAt(wrapped, wrapped[3], 400, 10))));
check(idOf(_reorderTargetAt(wrapped, wrapped[0], 400, 35)) === 'append',
      'far right of the LAST row appends',
      String(idOf(_reorderTargetAt(wrapped, wrapped[0], 400, 35))));
check(idOf(_reorderTargetAt(wrapped, wrapped[0], 10, 35)) === 2,
      'row two, left of chip 2 inserts before chip 2',
      String(idOf(_reorderTargetAt(wrapped, wrapped[0], 10, 35))));
check(idOf(_reorderTargetAt(wrapped, wrapped[0], 10, -5)) === 1,
      'above every row inserts before the first non-dragged chip',
      String(idOf(_reorderTargetAt(wrapped, wrapped[0], 10, -5))));
check(idOf(_reorderTargetAt(wrapped, wrapped[0], 400, 100)) === 'append',
      'below every row appends');

console.log('\nwiring — both editors route through the shared helper');
const matchSrc = fs.readFileSync(
    path.join(__dirname, '..', 'app', 'static', 'js', 'match.js'), 'utf8');
const manualSrc = fs.readFileSync(
    path.join(__dirname, '..', 'app', 'static', 'js', 'manual.js'), 'utf8');

check(/enableChipReorder\(el, '\.perf-chip', '\.perf-arrow'/.test(matchSrc),
      'match cards enable dragging and exclude the arrows');
check(/_movePerformerTo\(index, i, i \+ d\)/.test(matchSrc),
      'match arrows delegate to the move function (one edit, two entry points)');
check(/enableChipReorder\(list, '\.chip', '\.chip-arrow, \.chip-remove'/.test(manualSrc),
      'manual editor enables dragging and excludes the arrows and ×');
check(/if \(type === 'performers'\) \{\s*enableChipReorder/.test(manualSrc),
      'manual editor makes ONLY performers draggable — tags are a set');
check(!/draggable\s*=\s*true|addEventListener\('dragstart'/.test(
          src + matchSrc + manualSrc),
      'no HTML5 drag API (no touch support; starts an OS drag on Linux)');

const css = fs.readFileSync(
    path.join(__dirname, '..', 'app', 'static', 'style.css'), 'utf8');
check(/touch-action:\s*none/.test(css),
      'touch-action:none present — without it a touch drag scrolls the page');

if (failures.length) {
    console.log(`\nFAIL — ${failures.length} check(s): ${failures.join(', ')}`);
    process.exit(1);
}
console.log('\nOK — moves are moves, wrapped rows resolve correctly, both editors share one path.');
