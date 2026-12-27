#!/usr/bin/env node
/**
 * Regression guard: the sign-in page lets the right password in and nothing else.
 *
 *   CHROME_PATH=/usr/bin/google-chrome node tools/login-page-check.js
 *
 * Starts its own server, because the shared one is on this machine and so is never
 * asked to sign in. A token is set for the same reason: with one, even a browser on
 * this machine needs a credential, which is what a browser elsewhere always needs.
 */
const { spawn } = require('child_process');
const fs = require('fs');
const net = require('net');
const os = require('os');
const path = require('path');

const REPOSITORY = path.join(__dirname, '..');
const CHROME = process.env.CHROME_PATH || '/usr/bin/google-chrome';
const VENV_PYTHON = path.join(REPOSITORY, '.venv', 'bin', 'python3');
const PYTHON = fs.existsSync(VENV_PYTHON) ? VENV_PYTHON : 'python3';
const EXIT_SKIPPED = 77;
const WAIT = { timeout: 15000, polling: 100 };
const OTHER_DEVICE_HOST = 'amm-on-the-lan.test';
const START_TIMEOUT_MS = 30000;
const PASSWORD_LINE = /shown only this once: (\S+)/;
const NEW_PASSWORD = 'Changed-In-The-Check-42';
const WEAK_PASSWORD = 'weak';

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

function freePort() {
    return new Promise((resolve, reject) => {
        const probe = net.createServer();
        probe.on('error', reject);
        probe.listen(0, '127.0.0.1', () => {
            const { port } = probe.address();
            probe.close(() => resolve(port));
        });
    });
}

/** Start the server and wait for the password it prints on its first start. */
function startServer(port, dataFolder) {
    const server = spawn(PYTHON, ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(port)], {
        cwd: REPOSITORY,
        env: { ...process.env, DATA_DIR: dataFolder, AMM_NATIVE: '0', AMM_API_TOKEN: 'login-check-token',
               AMM_UPDATE_CHECK: '0', PYTHONDONTWRITEBYTECODE: '1', PYTHONUNBUFFERED: '1' },
    });
    const password = new Promise((resolve, reject) => {
        let output = '';
        const timer = setTimeout(() => reject(new Error(`no password was printed:\n${output}`)), START_TIMEOUT_MS);
        const read = chunk => {
            output += chunk;
            const found = PASSWORD_LINE.exec(output);
            if (!found) return;
            clearTimeout(timer);
            resolve(found[1]);
        };
        server.stdout.on('data', read);
        server.stderr.on('data', read);
    });
    return { server, password };
}

async function waitUntilHealthy(url) {
    const deadline = Date.now() + START_TIMEOUT_MS;
    while (Date.now() < deadline) {
        const healthy = await fetch(`${url}/api/health`).then(response => response.ok, () => false);
        if (healthy) return;
        await new Promise(resolve => setTimeout(resolve, WAIT.polling));
    }
    throw new Error('the server did not become healthy');
}

const screenShown = page => page.evaluate(() => !document.getElementById('login-screen').hidden);

async function submit(page, password) {
    await page.$eval('#login-secret', (field, value) => { field.value = value; }, password);
    await page.click('#login-submit');
}

async function changePassword(page, current, next) {
    await page.evaluate((currentValue, nextValue) => {
        document.getElementById('access-current').value = currentValue;
        document.getElementById('access-new').value = nextValue;
        document.getElementById('access-repeat').value = nextValue;
        document.getElementById('access-change').click();
    }, current, next);
    await page.waitForFunction(() => document.getElementById('access-message').textContent !== '', WAIT);
    return page.evaluate(() => {
        const message = document.getElementById('access-message');
        const text = message.textContent;
        message.textContent = '';
        return { text, isError: message.classList.contains('is-error') };
    });
}

(async () => {
    const dataFolder = fs.mkdtempSync(path.join(os.tmpdir(), 'amm-login-check-'));
    const port = await freePort();
    const url = `http://127.0.0.1:${port}`;
    const { server, password } = startServer(port, dataFolder);
    let browser;
    try {
        const generated = await password;
        await waitUntilHealthy(url);
        // A name for the same server that is not this machine's own, as another device would use.
        browser = await puppeteer.launch({ executablePath: CHROME, args: [
            '--no-sandbox', '--disable-dev-shm-usage', `--host-resolver-rules=MAP ${OTHER_DEVICE_HOST} 127.0.0.1`] });
        const page = await browser.newPage();
        const warned = address => page.goto(address, { waitUntil: 'domcontentloaded' })
            .then(() => page.waitForFunction(() => document.getElementById('login-lead').textContent.includes('password'), WAIT))
            .then(() => page.$eval('#login-insecure', note => ({ shown: !note.hidden && note.offsetHeight > 0, text: note.textContent })));
        const fromAnotherDevice = await warned(`http://${OTHER_DEVICE_HOST}:${port}`);
        check(fromAnotherDevice.shown && /not encrypted/.test(fromAnotherDevice.text) && !/auth\./.test(fromAnotherDevice.text),
              'over plain HTTP from another device, the sign-in page says the connection can be read', fromAnotherDevice.text.slice(0, 60));
        const fromThisMachine = await warned(url);
        check(!fromThisMachine.shown, 'on this machine itself it does not');
        const decided = await page.evaluate(() => [
            ['https:', 'media.example'], ['http:', 'localhost'], ['http:', '[::1]'], ['http:', 'amm.localhost'],
            ['http:', '192.0.2.20'], ['http:', 'nas'],
        ].map(([protocol, hostname]) => _signInCanBeRead({ protocol, hostname })).join());
        check(decided === 'false,false,false,false,true,true', 'HTTPS and the names for this machine are not warned about; a LAN address and a bare name are', decided);

        await page.waitForFunction(() => !document.getElementById('login-screen').hidden, WAIT);
        check(true, 'a browser that has not signed in gets the sign-in page');
        await page.waitForFunction(() => document.getElementById('login-lead').textContent.includes('password'), WAIT);
        const words = await page.$eval('#login-screen', screen => screen.innerText);
        check(!/\bauth\.[a-z_]+/.test(words), 'every word on it is translated', words.replace(/\s+/g, ' ').slice(0, 80));

        await submit(page, 'not-the-password');
        await page.waitForFunction(() => document.getElementById('login-error').textContent !== '', WAIT);
        check(await screenShown(page), 'a wrong password stays on the sign-in page and says so',
              await page.$eval('#login-error', error => error.textContent));

        await submit(page, generated);
        await page.waitForFunction(() => document.getElementById('login-screen').hidden, WAIT);
        const cookies = await page.cookies();
        const session = cookies.find(cookie => cookie.name === 'amm_session');
        check(!!session && session.httpOnly && !session.value.includes(generated),
              'the right password opens the app and leaves an HttpOnly cookie that is not the password');
        check(await page.$eval('#login-secret', field => field.value === ''), 'and the password is cleared from the page');
        check(await page.evaluate(async () => (await fetch('/api/settings')).ok), 'the app can then use the API');

        await page.waitForFunction(() => !document.getElementById('access-section').hidden, WAIT);
        const weak = await changePassword(page, generated, WEAK_PASSWORD);
        check(weak.isError && /12/.test(weak.text), 'Settings refuses a weak new password and says what it needs', weak.text);
        const wrong = await changePassword(page, 'not-the-current-one', NEW_PASSWORD);
        check(wrong.isError, 'and a wrong current password', wrong.text);
        const changed = await changePassword(page, generated, NEW_PASSWORD);
        check(!changed.isError, 'a strong new password is accepted', changed.text);
        check(await page.evaluate(async () => (await fetch('/api/settings')).ok), 'this browser stays signed in after the change');

        await page.evaluate(() => document.getElementById('access-sign-out').click());
        await page.waitForNavigation({ waitUntil: 'domcontentloaded' });
        await page.waitForFunction(() => !document.getElementById('login-screen').hidden, WAIT);
        check(true, 'signing out brings the sign-in page back');
        await submit(page, generated);
        await page.waitForFunction(() => document.getElementById('login-error').textContent !== '', WAIT);
        check(await screenShown(page), 'the old password no longer works');
        await submit(page, NEW_PASSWORD);
        await page.waitForFunction(() => document.getElementById('login-screen').hidden, WAIT);
        check(true, 'the new one does');
    } finally {
        if (browser) await browser.close();
        server.kill();
        fs.rmSync(dataFolder, { recursive: true, force: true });
    }
    if (failures.length) {
        console.log(`\nFAILED (${failures.length})`);
        process.exit(1);
    }
    console.log('\nOK — the sign-in page admits the right password, and Settings changes it.');
})().catch(error => {
    console.error(error);
    process.exit(1);
});
