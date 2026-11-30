#!/usr/bin/env node
/**
 * Regression guard: every value put into HTML built from a template is escaped (A13).
 *
 *   node tools/html-interpolation-check.js
 *
 * A studio name went into the manual editor's suggestions as raw HTML and ran
 * script in the app. This reads every frontend file and, in each template literal
 * that builds HTML, accepts an interpolation only when it is:
 *   - escapeHtml(...), the one escaping helper;
 *   - a name or call ending in "Html": markup that is already escaped, by convention;
 *   - a number (a literal, Number(), Math.*(), .length, a name ending in Index,
 *     Count or Total, or a loop index i / gi / idx);
 *   - a string literal, or a nested template, which is checked the same way;
 *   - a ternary whose outcomes all pass.
 * Anything else is reported with its file and line. No browser, no server.
 */
const fs = require('fs');
const path = require('path');

const FOLDER = path.join(__dirname, '..', 'app', 'static', 'js');
const HTML_TAG = /<[a-zA-Z\/!]/;
const NUMBER_FORMS = [/^\d+$/, /^Number\(/, /^Math\.\w+\(/, /\.length$/, /^(i|gi|idx)$/, /(Index|Count|Total)$/];
// A "/" right after one of these (or at the start) opens a regex literal, not a division.
const REGEX_MAY_FOLLOW = '(,=:[!&|?{};+-*%<>~^';
const REGEX_KEYWORDS = new Set(['return', 'typeof', 'case', 'in', 'of', 'void', 'delete', 'instanceof', 'new', 'throw',
                                'else', 'do', 'yield', 'await']);

/** Every template literal in `source`, nested ones inside their parent's interpolations. */
function parseTemplates(source) {
    let position = 0;
    const skipQuoted = quote => {
        position++;
        while (position < source.length && source[position] !== quote) {
            if (source[position] === '\\') position++;
            position++;
        }
        position++;
    };
    const skipRegex = () => {
        let inClass = false;
        position++;
        while (position < source.length && (inClass || source[position] !== '/')) {
            if (source[position] === '\\') position++;
            else if (source[position] === '[') inClass = true;
            else if (source[position] === ']') inClass = false;
            position++;
        }
        position++;
    };
    // Whether a "/" at `position` opens a regex literal: it follows an operator, a
    // bracket or a keyword such as `return`, never a value it could divide.
    const opensRegex = () => {
        let index = position - 1;
        while (index >= 0 && /\s/.test(source[index])) index--;
        if (index < 0 || REGEX_MAY_FOLLOW.includes(source[index])) return true;
        const word = source.slice(0, index + 1).match(/[A-Za-z_$]+$/);
        return Boolean(word) && REGEX_KEYWORDS.has(word[0]);
    };
    // Steps over a comment, a quoted string or a regex literal; false when there is none here.
    const skipNonCode = () => {
        const character = source[position];
        const next = source[position + 1];
        if (character === '/' && next === '/') {
            const end = source.indexOf('\n', position);
            position = end < 0 ? source.length : end;
            return true;
        }
        if (character === '/' && next === '*') {
            const end = source.indexOf('*/', position + 2);
            position = end < 0 ? source.length : end + 2;
            return true;
        }
        if (character === "'" || character === '"') { skipQuoted(character); return true; }
        if (character === '/' && opensRegex()) { skipRegex(); return true; }
        return false;
    };
    const readTemplate = () => {
        const template = { text: '', interpolations: [] };
        position++;
        while (position < source.length && source[position] !== '`') {
            if (source[position] === '\\') {
                template.text += source.slice(position, position + 2);
                position += 2;
                continue;
            }
            if (source[position] === '$' && source[position + 1] === '{') {
                position += 2;
                const start = position;
                const nested = [];
                let depth = 1;
                while (position < source.length && depth) {
                    const character = source[position];
                    if (character === '`') { nested.push(readTemplate()); continue; }
                    if (skipNonCode()) continue;
                    if (character === '{') depth++;
                    if (character === '}') depth--;
                    if (depth) position++;
                }
                template.interpolations.push({
                    expression: source.slice(start, position).trim(),
                    line: source.slice(0, start).split('\n').length,
                    nested,
                });
                template.text += '\u0000';
                position++;
                continue;
            }
            template.text += source[position];
            position++;
        }
        position++;
        return template;
    };
    const found = [];
    while (position < source.length) {
        if (source[position] === '`') { found.push(readTemplate()); continue; }
        if (skipNonCode()) continue;
        position++;
    }
    return found;
}

/** Index of `wanted` at the top level of `text` (outside brackets, strings and templates), or -1. */
function topLevelIndex(text, wanted, from = 0) {
    let depth = 0;
    for (let index = from; index < text.length; index++) {
        const character = text[index];
        if (character === "'" || character === '"' || character === '`') {
            index++;
            while (index < text.length && text[index] !== character) {
                if (text[index] === '\\') index++;
                index++;
            }
            continue;
        }
        if ('([{'.includes(character)) depth++;
        if (')]}'.includes(character)) depth--;
        if (depth === 0 && text.startsWith(wanted, index)) return index;
    }
    return -1;
}

/** Whether `text` is one call, `name(...)`, with nothing after its closing bracket. */
function isWholeCall(text, name) {
    if (!text.startsWith(`${name}(`)) return false;
    return topLevelIndex(text, ')', name.length) === text.length - 1 || text.endsWith(')') &&
        topLevelIndex(text.slice(0, -1), ')', name.length) < 0;
}

function withoutComments(text) {
    return text.replace(/\/\*[\s\S]*?\*\//g, '').trim();
}

function isSafe(expression) {
    const text = withoutComments(expression);
    if (text.startsWith('(') && text.endsWith(')') && topLevelIndex(text, ')') === text.length - 1) {
        return isSafe(text.slice(1, -1));
    }
    const question = topLevelIndex(text, '?');
    if (question > 0 && text[question + 1] !== '.' && text[question + 1] !== '?') {
        const colon = topLevelIndex(text, ':', question + 1);
        return colon > 0 && isSafe(text.slice(question + 1, colon)) && isSafe(text.slice(colon + 1));
    }
    if (/^'[^']*'$/.test(text) || /^"[^"]*"$/.test(text) || /^`[\s\S]*`$/.test(text)) return true;
    if (isWholeCall(text, 'escapeHtml')) return true;
    if (/^[\w$.]*Html$/.test(text)) return true;
    const call = text.match(/^([\w$.]*Html)\(/);
    if (call && isWholeCall(text, call[1])) return true;
    return NUMBER_FORMS.some(form => form.test(text));
}

function unsafeInterpolations(template, inHtml, file, problems) {
    const html = inHtml || HTML_TAG.test(template.text);
    for (const interpolation of template.interpolations) {
        if (html && !isSafe(interpolation.expression)) {
            problems.push(`${file}:${interpolation.line}  \${${interpolation.expression.replace(/\s+/g, ' ').slice(0, 90)}}`);
        }
        // A template inside escapeHtml(...) is escaped as a whole, so it is text, not HTML.
        const escaped = isWholeCall(withoutComments(interpolation.expression), 'escapeHtml');
        for (const nested of interpolation.nested) unsafeInterpolations(nested, html && !escaped, file, problems);
    }
}

const problems = [];
for (const file of fs.readdirSync(FOLDER).filter(name => name.endsWith('.js')).sort()) {
    for (const template of parseTemplates(fs.readFileSync(path.join(FOLDER, file), 'utf8'))) {
        unsafeInterpolations(template, false, file, problems);
    }
}

if (problems.length) {
    console.log('Values put into HTML without escapeHtml (or an ...Html name for markup already escaped):');
    for (const problem of problems) console.log(`  FAIL  ${problem}`);
    console.log(`\nFAILED (${problems.length})`);
    process.exit(1);
}
console.log('OK — every value in HTML-building templates is escaped.');
