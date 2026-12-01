#!/usr/bin/env node
/**
 * Regression guard: the desktop updater installs only what a SHA-256 proves.
 *
 *   node tools/updater-verification-check.js [path/to/updater.js] [path/to/main.js]
 *
 * No network and no Electron: https.get is replaced by canned GitHub responses,
 * and the update section of main.js runs in a sandbox with stand-ins for IPC.
 * A release without a digest used to download and install on its size alone,
 * so a changed file of the same size went through.
 */

const assert = require('assert');
const crypto = require('crypto');
const fs = require('fs');
const https = require('https');
const os = require('os');
const path = require('path');
const vm = require('vm');
const { EventEmitter } = require('events');
const { PassThrough } = require('stream');

const repository = path.join(__dirname, '..');
const updaterPath = path.resolve(process.argv[2] || path.join(repository, 'electron', 'updater.js'));
const mainPath = path.resolve(process.argv[3] || path.join(repository, 'electron', 'main.js'));

const RELEASE_URL = 'https://github.com/owner/repo/releases/download/v9.9.9/app_9.9.9_amd64.deb';
const STORAGE_URL = 'https://objects.githubusercontent.com/storage/app_9.9.9_amd64.deb';
const RELEASED = Buffer.from('the released package bytes');
const TAMPERED = Buffer.from('the tampered package bytes');
const RELEASED_DIGEST = `sha256:${crypto.createHash('sha256').update(RELEASED).digest('hex')}`;

let routes = {};
let requests = [];
https.get = (url, _settings, respond) => {
    const address = String(url);
    requests.push(address);
    const request = new EventEmitter();
    request.setTimeout = () => request;
    const route = routes[address];
    setImmediate(() => {
        if (!route) return request.emit('error', new Error(`unexpected request ${address}`));
        const response = new PassThrough();
        response.statusCode = route.status || 200;
        response.headers = route.location ? { location: route.location } : {};
        respond(response);
        if (route.failAfter) {
            response.write(route.body.subarray(0, route.failAfter));
            return setImmediate(() => response.emit('error', new Error('connection reset')));
        }
        response.end(route.body || Buffer.alloc(0));
    });
    return request;
};

const updater = require(updaterPath);
const workspace = fs.mkdtempSync(path.join(os.tmpdir(), 'amm-updater-check-'));
const failures = [];

async function check(label, body) {
    routes = {};
    requests = [];
    const folder = fs.mkdtempSync(path.join(workspace, 'case-'));
    try {
        await body(folder);
        console.log(`  PASS  ${label}`);
    } catch (error) {
        console.log(`  FAIL  ${label} — ${error.message}`);
        failures.push(label);
    }
}

async function rejection(promise) {
    try {
        await promise;
    } catch (error) {
        return error;
    }
    throw new Error('it was accepted');
}

const leftovers = folder => fs.readdirSync(folder).filter(name => name.endsWith('.part'));
const unverifiable = error => error.code === updater.UNVERIFIABLE;

function serveRelease(body = RELEASED) {
    routes[RELEASE_URL] = { status: 302, location: STORAGE_URL };
    routes[STORAGE_URL] = { body };
}

function loadUpdateHandlers(asset, downloadsFolder) {
    const source = fs.readFileSync(mainPath, 'utf8');
    const start = source.indexOf('// ── Software update');
    const end = source.indexOf('// ── Externally-installed');
    const handlers = {};
    const installs = [];
    const sandbox = {
        console: { error() {} }, setImmediate, setTimeout, clearTimeout, process: { env: {} },
        fs, path, require: () => updater,
        ipcMain: { handle: (channel, handler) => { handlers[channel] = handler; } },
        http: {
            get: (_url, ...rest) => {
                const respond = rest.pop();
                const response = new PassThrough();
                setImmediate(() => {
                    respond(response);
                    response.end(JSON.stringify({ update: { latest: '9.9.9', assets: [asset] } }));
                });
                return new EventEmitter();
            },
        },
        app: { getPath: () => downloadsFolder, getVersion: () => '1.0.0' },
        shell: { showItemInFolder() {} },
        spawn: (...command) => { installs.push(command); throw new Error('no package manager here'); },
        detectPackageType: () => 'deb', checkInstalledVersionChanged() {},
        PORT: 8899, backendOrigin: () => 'http://127.0.0.1:8899',
        API_TOKEN: 'token', API_TOKEN_HEADER: 'x-token', mainWindow: null,
        pickAsset: updater.pickAsset, downloadAsset: updater.downloadAsset, verifyFile: updater.verifyFile,
        UNVERIFIABLE: updater.UNVERIFIABLE,
    };
    vm.createContext(sandbox);
    vm.runInContext(source.slice(start, end), sandbox);
    const sender = { send() {} };
    return {
        download: () => handlers['update:download']({ sender }),
        install: () => handlers['update:install'](),
        installs,
    };
}

const releaseAsset = digest => ({ name: 'app_9.9.9_amd64.deb', url: RELEASE_URL, size: RELEASED.length, digest });

(async () => {
    await check('each package type picks its x64 asset, never an arm64 AppImage', async () => {
        // A release from before arm64 was dropped carries both, and the AppImage has no x64 suffix.
        const assets = ['App-1.0.0-arm64.AppImage', 'App-1.0.0.AppImage', 'app_1.0.0_arm64.deb',
                        'app_1.0.0_amd64.deb', 'app-1.0.0.aarch64.rpm', 'app-1.0.0.x86_64.rpm'].map(name => ({ name }));
        const picked = type => (updater.pickAsset(assets, type) || {}).name;
        assert.deepStrictEqual(['appimage', 'deb', 'rpm', 'snap'].map(picked),
                               ['App-1.0.0.AppImage', 'app_1.0.0_amd64.deb', 'app-1.0.0.x86_64.rpm', undefined]);
    });

    await check('a release digest is read in the form GitHub publishes it', async () => {
        const hex = RELEASED_DIGEST.slice('sha256:'.length);
        assert.strictEqual(updater.releaseDigest(RELEASED_DIGEST.toUpperCase().replace('SHA256:', 'sha256:')), hex);
        assert.strictEqual(updater.releaseDigest(hex), hex);
        for (const unusable of [undefined, null, '', 'sha256:', 'sha256:abc', `sha512:${hex}`, `md5:${hex}`, 42]) {
            assert.strictEqual(updater.releaseDigest(unusable), '', `accepted ${String(unusable)}`);
        }
    });

    await check('a release without a digest is refused before anything is fetched', async folder => {
        serveRelease();
        const dest = path.join(folder, 'app.deb');
        for (const digest of [undefined, '', 'sha512:00', 'sha256:not-hex']) {
            const error = await rejection(updater.downloadAsset(RELEASE_URL, dest, { expectedSize: RELEASED.length, digest }));
            assert.ok(unverifiable(error), `digest ${String(digest)}: ${error.message}`);
        }
        assert.deepStrictEqual(requests, []);
        assert.deepStrictEqual(fs.readdirSync(folder), []);
    });

    await check('a matching download is followed through the GitHub redirect and kept', async folder => {
        serveRelease();
        const dest = path.join(folder, 'app.deb');
        await updater.downloadAsset(RELEASE_URL, dest, { expectedSize: RELEASED.length, digest: RELEASED_DIGEST });
        assert.ok(fs.readFileSync(dest).equals(RELEASED));
        assert.deepStrictEqual(requests, [RELEASE_URL, STORAGE_URL]);
        assert.deepStrictEqual(leftovers(folder), []);
    });

    await check('a same-size changed download is refused and only its own partial removed', async folder => {
        serveRelease(TAMPERED);
        const dest = path.join(folder, 'app.deb');
        const decoy = `${dest}.part`;
        fs.writeFileSync(decoy, 'somebody else');
        const error = await rejection(updater.downloadAsset(RELEASE_URL, dest, { expectedSize: RELEASED.length, digest: RELEASED_DIGEST }));
        assert.match(error.message, /checksum/i);
        assert.ok(!fs.existsSync(dest), 'the tampered file landed');
        assert.strictEqual(fs.readFileSync(decoy, 'utf8'), 'somebody else');
        assert.deepStrictEqual(leftovers(folder), ['app.deb.part']);
    });

    await check('a short or broken download is refused and cleaned up', async folder => {
        const dest = path.join(folder, 'app.deb');
        serveRelease(RELEASED.subarray(0, 5));
        const short = await rejection(updater.downloadAsset(RELEASE_URL, dest, { expectedSize: RELEASED.length, digest: RELEASED_DIGEST }));
        assert.match(short.message, /size mismatch/i);
        routes[STORAGE_URL] = { body: RELEASED, failAfter: 4 };
        const broken = await rejection(updater.downloadAsset(RELEASE_URL, dest, { expectedSize: RELEASED.length, digest: RELEASED_DIGEST }));
        assert.match(broken.message, /connection reset/);
        await new Promise(resolve => setTimeout(resolve, 20));
        assert.deepStrictEqual(fs.readdirSync(folder), []);
    });

    await check('a redirect off GitHub is refused', async folder => {
        routes[RELEASE_URL] = { status: 302, location: 'https://downloads.example.com/app.deb' };
        const error = await rejection(updater.downloadAsset(RELEASE_URL, path.join(folder, 'app.deb'), { digest: RELEASED_DIGEST }));
        assert.match(error.message, /non-GitHub host/);
        assert.deepStrictEqual(fs.readdirSync(folder), []);
    });

    await check('the file is checked again before install, digest required', async folder => {
        const file = path.join(folder, 'app.deb');
        fs.writeFileSync(file, RELEASED);
        assert.strictEqual(await updater.verifyFile(file, { expectedSize: RELEASED.length, digest: RELEASED_DIGEST }), file);
        assert.ok(unverifiable(await rejection(updater.verifyFile(file, { expectedSize: RELEASED.length }))));
        fs.writeFileSync(file, TAMPERED);
        assert.match((await rejection(updater.verifyFile(file, { expectedSize: RELEASED.length, digest: RELEASED_DIGEST }))).message, /checksum changed/);
        fs.unlinkSync(file);
        assert.match((await rejection(updater.verifyFile(file, { digest: RELEASED_DIGEST }))).message, /no longer there/);
    });

    await check('the app reports an unverifiable release and has nothing to install', async folder => {
        serveRelease();
        const update = loadUpdateHandlers(releaseAsset(null), folder);
        const result = await update.download();
        assert.strictEqual(result.ok, false);
        assert.strictEqual(result.unverifiable, true);
        assert.deepStrictEqual(requests, []);
        assert.strictEqual((await update.install()).ok, false);
        assert.deepStrictEqual(update.installs, []);
    });

    await check('a second download or an install waits for the running download', async folder => {
        serveRelease();
        const update = loadUpdateHandlers(releaseAsset(RELEASED_DIGEST), folder);
        const verified = await update.download();
        assert.strictEqual(verified.ok, true, verified.error);
        requests = [];
        const first = update.download();
        const second = await update.download();
        const install = await update.install();
        assert.strictEqual(second.ok, false, 'a second download started');
        assert.strictEqual(install.ok, false, 'an install started mid-download');
        assert.deepStrictEqual(update.installs, [], 'the package manager ran mid-download');
        const done = await first;
        assert.strictEqual(done.ok, true, done.error);
        assert.deepStrictEqual(requests, [RELEASE_URL, STORAGE_URL]);
    });

    await check('a verified download is checked again and handed to the package manager', async folder => {
        serveRelease();
        const update = loadUpdateHandlers(releaseAsset(RELEASED_DIGEST), folder);
        assert.strictEqual((await update.download()).ok, true);
        fs.writeFileSync(path.join(folder, 'app_9.9.9_amd64.deb'), TAMPERED);
        assert.match((await update.install()).error, /checksum changed/);
        assert.deepStrictEqual(update.installs, []);
        assert.strictEqual((await update.download()).ok, true);
        await update.install();
        assert.strictEqual(update.installs.length, 1);
        assert.ok(update.installs[0][1].includes(path.join(folder, 'app_9.9.9_amd64.deb')));
    });

    fs.rmSync(workspace, { recursive: true, force: true });
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — only a download its SHA-256 proves can be installed.');
})();
