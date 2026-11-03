/**
 * Update-download helpers for the desktop shell (deb / rpm / AppImage).
 *
 * Plain Node — no Electron imports — so the logic is unit-testable outside
 * the app. main.js owns the platform wiring (package-type detection, IPC,
 * Downloads path, reveal-in-file-manager); this module owns the two pure
 * jobs: picking the right release asset and downloading it safely.
 *
 * Safety properties of downloadAsset():
 *  - HTTPS only, host allow-listed to GitHub (github.com /
 *    *.githubusercontent.com — release assets redirect there). A poisoned
 *    asset URL can never make the app fetch from elsewhere.
 *  - Requires the release's sha256 digest. Without a usable one nothing is
 *    fetched (UNVERIFIABLE): the size alone cannot tell a changed file apart.
 *  - Writes to a partial file only it created, and renames it into place only
 *    after BOTH the expected byte size and the digest match — a truncated or
 *    tampered download never lands under the final filename.
 *
 * The digest comes from the same GitHub release as the file, so it proves the
 * download is what that release published, not who published it.
 */

"use strict";

const https = require("https");
const fs = require("fs");
const crypto = require("crypto");
const { URL } = require("url");

const ALLOWED_HOSTS = /(^|\.)github\.com$|(^|\.)githubusercontent\.com$/i;
const SHA256_DIGEST = /^(?:sha256:)?([0-9a-f]{64})$/i;
const UNVERIFIABLE = "ERR_UPDATE_UNVERIFIABLE";
const PARTIAL_NAME_BYTES = 6;

// Suffix per (packageType, arch), matching electron-builder's artifact names:
//   adult-media-manager_X.Y.Z_amd64.deb / adult-media-manager-X.Y.Z.x86_64.rpm
//   Adult.Media.Manager-X.Y.Z.AppImage
// x64 AppImage is the unsuffixed one, so it is matched by exclusion in
// pickAsset() rather than listed here.
const SUFFIX = {
    "deb:x64": "_amd64.deb",
    "deb:arm64": "_arm64.deb",
    "rpm:x64": ".x86_64.rpm",
    "rpm:arm64": ".aarch64.rpm",
    "appimage:arm64": "-arm64.AppImage",
};

/** Pick the release asset matching this install's package type + CPU arch.
 *  `assets` is the list from /api/version → update.assets. Returns the asset
 *  object or null when the release carries no matching package. */
function pickAsset(assets, pkgType, arch) {
    if (!Array.isArray(assets)) return null;
    if (pkgType === "appimage" && arch !== "arm64") {
        return assets.find(a => a && typeof a.name === "string"
            && a.name.endsWith(".AppImage") && !/arm64/i.test(a.name)) || null;
    }
    const suffix = SUFFIX[`${pkgType}:${arch}`];
    if (!suffix) return null;
    return assets.find(a => a && typeof a.name === "string" && a.name.endsWith(suffix)) || null;
}

/** The lowercase hex sha256 of a GitHub asset digest ("sha256:<hex>"), or ""
 *  when it is missing or uses anything else. */
function releaseDigest(digest) {
    const match = SHA256_DIGEST.exec(typeof digest === "string" ? digest : "");
    return match ? match[1].toLowerCase() : "";
}

function unverifiableError() {
    const error = new Error("This release publishes no SHA-256 checksum for the package, so it can't be verified");
    error.code = UNVERIFIABLE;
    return error;
}

/** Download `url` to `dest` with redirect following (max 5), size and sha256
 *  verification, and per-percent progress callbacks. Resolves to `dest`. */
function downloadAsset(url, dest, { expectedSize, digest, onProgress } = {}, redirects = 0) {
    return new Promise((resolve, reject) => {
        const want = releaseDigest(digest);
        if (!want) return reject(unverifiableError());
        let u;
        try { u = new URL(url); } catch { return reject(new Error(`Bad download URL`)); }
        if (u.protocol !== "https:" || !ALLOWED_HOSTS.test(u.hostname)) {
            return reject(new Error(`Refusing download from non-GitHub host: ${u.hostname}`));
        }

        const req = https.get(u, {
            headers: { "User-Agent": "AMM-updater", "Accept": "application/octet-stream" },
        }, res => {
            // GitHub asset URLs redirect to objects.githubusercontent.com.
            if ([301, 302, 303, 307, 308].includes(res.statusCode)) {
                res.resume();
                if (redirects >= 5) return reject(new Error("Too many redirects"));
                let next;
                try { next = new URL(res.headers.location, u).toString(); }
                catch { return reject(new Error("Bad redirect location")); }
                return resolve(downloadAsset(next, dest, { expectedSize, digest, onProgress }, redirects + 1));
            }
            if (res.statusCode !== 200) {
                res.resume();
                return reject(new Error(`Download failed: HTTP ${res.statusCode}`));
            }

            // A fresh name opened exclusively: a file already in Downloads is
            // never written through or removed, only the one created here.
            const tmp = `${dest}.${crypto.randomBytes(PARTIAL_NAME_BYTES).toString("hex")}.part`;
            const out = fs.createWriteStream(tmp, { mode: 0o644, flags: "wx" });
            let created = false;
            let failure = null;
            out.on("open", () => { created = true; });
            const hash = crypto.createHash("sha256");
            const total = expectedSize || parseInt(res.headers["content-length"] || "0", 10) || 0;
            let got = 0;
            let lastPct = -1;

            res.on("data", chunk => {
                got += chunk.length;
                hash.update(chunk);
                if (onProgress && total) {
                    const pct = Math.min(100, Math.round((100 * got) / total));
                    if (pct !== lastPct) { lastPct = pct; onProgress(pct, got, total); }
                }
            });
            res.pipe(out);

            const fail = err => {
                failure = failure || err;
                out.destroy();
            };

            // Decided on close, once the file is settled: a failure that
            // arrives while it is still opening must not leave it behind.
            out.on("close", () => {
                try {
                    if (failure) throw failure;
                    if (expectedSize && got !== expectedSize) {
                        throw new Error(`Size mismatch: got ${got} bytes, expected ${expectedSize}`);
                    }
                    if (hash.digest("hex") !== want) {
                        throw new Error("Checksum mismatch — the download is corrupted or tampered with");
                    }
                    fs.renameSync(tmp, dest);
                    resolve(dest);
                } catch (err) {
                    if (created) fs.unlink(tmp, () => {});
                    reject(err);
                }
            });
            out.on("error", fail);
            res.on("error", fail);
        });

        req.on("error", reject);
        // Inactivity timeout (not total duration — big files on slow links are fine).
        req.setTimeout(30000, () => req.destroy(new Error("Download timed out (no data for 30 s)")));
    });
}

/** Re-verify an already-downloaded file (size + sha256) by streaming it —
 *  never loads it into memory. Called immediately before install to close the
 *  window between download-time verification and install-time use: a file
 *  swapped in ~/Downloads after the download can never reach the package
 *  manager. Resolves to `file`, rejects on any mismatch. */
function verifyFile(file, { expectedSize, digest } = {}) {
    return new Promise((resolve, reject) => {
        const want = releaseDigest(digest);
        if (!want) return reject(unverifiableError());
        let st;
        try { st = fs.statSync(file); }
        catch { return reject(new Error("Downloaded update is no longer there — download it again")); }
        if (expectedSize && st.size !== expectedSize) {
            return reject(new Error("File size changed since download — refusing to install it"));
        }
        const hash = crypto.createHash("sha256");
        const s = fs.createReadStream(file);
        s.on("data", c => hash.update(c));
        s.on("error", reject);
        s.on("end", () => {
            if (hash.digest("hex") !== want) {
                reject(new Error("File checksum changed since download — refusing to install it"));
            } else {
                resolve(file);
            }
        });
    });
}

module.exports = { pickAsset, releaseDigest, downloadAsset, verifyFile, SUFFIX, ALLOWED_HOSTS, UNVERIFIABLE };
