#!/usr/bin/env node
/**
 * Regression guard: the desktop window opens only the backend's own pages (A15).
 *
 *   node tools/electron-navigation-check.js
 *
 * The window-open filter was a prefix test, so http://localhost.example and
 * http://127.0.0.1@example opened inside the app, and nothing guarded in-page
 * navigation. Runs electron/main.js's own helpers in a sandbox; no Electron needed.
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const source = fs.readFileSync(path.join(__dirname, '..', 'electron', 'main.js'), 'utf8');
const PORT = 47821;

function extract(pattern) {
    const start = source.search(pattern);
    if (start < 0) throw new Error(`${pattern} not found in electron/main.js`);
    if (!source.slice(start, source.indexOf('\n', start)).includes('{')) {
        return source.slice(start, source.indexOf(';', start) + 1);
    }
    let depth = 0;
    for (let index = source.indexOf('{', start); index < source.length; index++) {
        if (source[index] === '{') depth++;
        else if (source[index] === '}' && --depth === 0) return source.slice(start, index + 1);
    }
    throw new Error(`${pattern} has no end`);
}

const opened = [];
const sandbox = { URL, PORT, shell: { openExternal: url => opened.push(url) } };
vm.createContext(sandbox);
vm.runInContext([/const SYSTEM_BROWSER_PROTOCOLS = /, /function backendOrigin\(/, /function parsedUrl\(/,
                 /function isBackendUrl\(/, /function openInSystemBrowser\(/].map(extract).join('\n'), sandbox);

const failures = [];
const check = (ok, label, detail = '') => {
    console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? '  — ' + detail : ''}`);
    if (!ok) failures.push(label);
};

check(sandbox.isBackendUrl(`http://127.0.0.1:${PORT}/static/index.html`), "the backend's own pages open in the app");
for (const url of ['http://localhost.example/', `http://127.0.0.1@example.test:${PORT}/`, 'http://127.0.0.1.nip.io/',
                   `http://127.0.0.1:${PORT + 1}/`, 'https://theporndb.net/', 'not a url']) {
    check(!sandbox.isBackendUrl(url), `${url} does not`);
}

for (const url of ['https://theporndb.net/scenes/1', 'http://example.test/']) sandbox.openInSystemBrowser(url);
for (const url of ['file:///etc/passwd', 'smb://nas/share', 'javascript:alert(1)', 'not a url']) sandbox.openInSystemBrowser(url);
check(JSON.stringify(opened) === JSON.stringify(['https://theporndb.net/scenes/1', 'http://example.test/']),
      'only http(s) links reach the system browser', JSON.stringify(opened));

const windowSetup = source.slice(source.indexOf('setWindowOpenHandler'), source.indexOf('function killPython'));
check(/on\("will-navigate", keepToBackend\)/.test(windowSetup) && /isBackendUrl\(url\)/.test(windowSetup),
      'in-page navigation is guarded the same way');
check(/on\("will-redirect", keepToBackend\)/.test(windowSetup), 'and so is a redirect during a navigation');

if (failures.length) {
    console.log(`\nFAILED (${failures.length})`);
    process.exit(1);
}
console.log('\nOK — the window opens only the backend.');
