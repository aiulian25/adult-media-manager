#!/usr/bin/env node
/**
 * Regression guard: the desktop app passes the user's backend settings on.
 *
 *   node tools/native-config-check.js [path/to/electron/main.js]
 *
 * No Electron: the real startPython runs in a sandbox with stand-ins for the
 * binary lookups and spawn, and the environment it would start Python with is
 * inspected. It used to pass on only the two API keys and the embed concurrency,
 * so AMM_UPDATE_CHECK=0 or AMM_FETCH_POSTERS=0 in the user's shell did nothing.
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repository = path.join(__dirname, '..');
const source = fs.readFileSync(process.argv[2] || path.join(repository, 'electron', 'main.js'), 'utf8');
const options = JSON.parse(fs.readFileSync(path.join(repository, 'app', 'backend-options.json'), 'utf8')).options;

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

function launch(parentEnv) {
    let spawned = null;
    const process = { env: parentEnv };
    const sandbox = {
        process, console: { log() {}, warn() {} }, String,
        os: { homedir: () => '/home/someone' }, path,
        fs: { mkdirSync() {}, existsSync: () => false },
        app: { getVersion: () => '0.0.0' },
        PORT: 8899, DATA_DIR: '/data-dir', XDG_DATA: '/xdg-data', XDG_CONFIG: '/xdg-config',
        API_TOKEN: 'launcher-token', BACKEND_OPTIONS: options,
        findPython: () => 'python3', findCwd: () => '/app', buildExtraRoots: () => '/launcher-roots',
        findPackagesDir: () => null, findBundledTool: () => null, findMkvpropedit: () => null,
        findMkvextract: () => null, findAtomicParsley: () => null,
        spawn: (_command, _arguments, settings) => {
            spawned = settings.env;
            return { stdout: { on() {} }, stderr: { on() {} }, on() {} };
        },
        pyProc: null,
    };
    vm.createContext(sandbox);
    vm.runInContext([extract('forwardBackendOptions'), extract('startPython')].join('\n\n'), sandbox);
    sandbox.startPython();
    return spawned;
}

const failures = [];
const check = (ok, label, detail = '') => {
    console.log(`  ${ok ? 'PASS' : 'FAIL'}  ${label}${detail ? ` — ${detail}` : ''}`);
    if (!ok) failures.push(label);
};

const native = options.filter(option => option.native).map(option => option.name);
const parent = { PATH: '/usr/bin', HOME: '/home/someone', AWS_SECRET_ACCESS_KEY: 'unrelated-secret',
                 GITHUB_TOKEN: 'unrelated-token', AMM_API_TOKEN: 'from-shell', AMM_EXTRA_ROOTS: '/from-shell',
                 DATA_DIR: '/from-shell', AMM_SCAN_WORKERS: '  4  ', AMM_HISTORY_MAX: '   ' };
for (const name of native) if (!(name in parent)) parent[name] = `value-of-${name}`;
parent.AMM_UPDATE_CHECK = '0';
parent.AMM_FETCH_POSTERS = '0';
const env = launch(parent);

check(env.AMM_UPDATE_CHECK === '0', 'the update-check opt-out reaches the backend');
check(env.AMM_FETCH_POSTERS === '0', 'the poster opt-out reaches the backend');
check(env.AMM_SCAN_WORKERS === '4', 'scan concurrency reaches it, trimmed');
check(!('AMM_HISTORY_MAX' in env), 'a blank value is left unset, so the default applies');
const missing = native.filter(name => !['AMM_HISTORY_MAX'].includes(name) && !(name in env));
check(missing.length === 0, 'every native option is passed on', missing.join(', '));
check(env.TPDB_API_KEY === 'value-of-TPDB_API_KEY', 'API keys still pass, as before');
check(env.AMM_API_TOKEN === 'launcher-token', "the launcher's own token is not overridden");
check(env.AMM_EXTRA_ROOTS === '/launcher-roots' && env.DATA_DIR === '/data-dir', 'nor its roots and data folder');
check(!('AWS_SECRET_ACCESS_KEY' in env) && !('GITHUB_TOKEN' in env), 'unrelated secrets are not passed on');
check(env.AMM_NATIVE === '1', 'the native flag is still set');

if (failures.length) {
    console.log(`\nFAILED (${failures.length})`);
    process.exit(1);
}
console.log('\nOK — the desktop app passes on every supported setting, and nothing else.');
