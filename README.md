# Adult Media Manager

**Self-hosted media organizer for adult collections — powered by ThePornDB & StashDB**

Automatically identifies, tags, and renames adult scene files using metadata from two independent databases. Scan a folder, match scenes with confidence scores and thumbnails, pick a naming template, and let the app do the rest — safely, with full undo support.

---

## Age Restriction

**THIS SOFTWARE IS INTENDED FOR ADULTS ONLY (18+)**

By using this software you confirm you are of legal age to access adult content in your jurisdiction. The authors accept no responsibility for misuse or violation of local laws.

---

## Screenshots

Clean, flat interface with a live naming-template preview and three built-in themes (Legacy, Dark, Light) — shown here in **Dark**.

<p align="center">
  <img src="docs/screenshots/amm-dark.png" alt="AMM main interface — scan, match and rename media" width="900">
</p>

**Confidence-scored matching** — every file gets a High / Medium band, a provenance badge (fingerprint hit / perceptual match / cached / confirmed), a thumbnail, tags and one-click actions:

<p align="center">
  <img src="docs/screenshots/amm-match.png" alt="AMM match results with confidence scores, badges and thumbnails" width="900">
</p>

| Manual metadata entry | Settings |
|:---------------------:|:--------:|
| [![Manual metadata entry — paste a StashDB or ThePornDB URL and Fetch, or edit by hand](docs/screenshots/amm-manual-edit.png)](docs/screenshots/amm-manual-edit.png) | [![Settings — language, theme, metadata write mode and API keys](docs/screenshots/amm-settings.png)](docs/screenshots/amm-settings.png) |

> _Screenshots use placeholder data — the studios, performers and thumbnails shown are entirely fictional._

---

## Features at a Glance

| | |
|---|---|
| Smart detection | Reads site, date, performers, title and quality from the file name and its folders. Names written by any of the built-in templates read back as written, including the default `{performer} - {scene} ({site})`. Where a release name does not say where the performers end and the title begins, each likely split is kept and the provider's own credits decide. A file whose NFO or catalog entry already holds the scene's ID for the selected provider is looked up by that ID instead of being searched for |
| Folder-context detection | A generically-named file inside `Vixen/` or `Site - Title (Date)/` folders inherits the site/title from the folder name (marked 📁) |
| Two databases | [ThePornDB](https://theporndb.net/) and [StashDB](https://stashdb.org/) — use one or both |
| Paste a scene link | Paste a `stashdb.org/scenes/…` or `theporndb.net/scenes/…` URL in manual edit and **Fetch** full metadata in one click — Save then honors the naming template (optional), pulls the cover art, reorders performers with ◀ ▶, and writes the NFO like any batch rename |
| Fingerprint matching | OSHash + stash-compatible perceptual-hash (pHash) lookups, labelled by what they rest on (a sampled file hash or a perceptual hash, never byte identity), with several or contradicted hits sent to review — batched (one query per 40 files) and reusing scan-computed hashes, so fingerprint matching is instant. A perceptual hash is computed once per version of a file and kept, whether or not the provider found a scene, so a later scan or match of the unchanged file decodes nothing. Results appear as each batch of 40 is answered |
| Second source | Off by default. With **Ask the other source when the chosen one finds nothing** on in Settings, a file the source you match against has no scene for is put to the other one, if its API key is set. A match it finds is marked with its source, the first source's closest scenes stay listed beside it, and locked fields are kept. A lookup that failed is retried, not passed on. Settings shows how many files it was asked about, how many it matched and how many of those you confirmed |
| Self-learning aliases | Confirmed matches teach performer aliases (from StashDB per-scene credits) and site abbreviations ("MFHM" → "My Friends Hot Mom") — matching gets smarter with use |
| Wrong match? Pick another | Every match keeps its runner-up candidates one click away — numbered rows with title, performers, site and date, and a **Use #N** button so it's always clear which one you picked |
| Ladies first | Female performers automatically lead `{performer}`/`{performers}`, the match cards and the NFO actor order (gender comes with the metadata; optional — switch back to source order in Settings). Per-file ◀ ▶ arrows on every match card reorder names by hand, with a live rename preview |
| Live streaming scan & match | Results appear as they're found; **Stop** a scan or **Cancel** a match at any time and keep the partial results |
| Per-field sources and locks | In the manual editor, **Sources and changes** compares ThePornDB and StashDB field by field: keep one source's title and the other's date, or lock a field. The choices are applied to every later match of the file — a locked field keeps its value, a chosen one follows its source — so the name, NFO and embedded tags all use the same accepted values. A card built from several sources says so (⧉) |
| Provider limits and retries | Every match run, tab and manual fetch shares one request budget per provider. Set each provider's size in **Settings → Requests to each provider at the same time**; the default of 5 is what one run used before. Identical lookups in flight at once, such as two files with the same name, are sent once. When a provider says to slow down (429), every request to it waits as asked, up to a minute, then is sent again. Server errors and dropped connections are retried twice. A rejected API key is not sent again until you change it or save Settings. A lookup that still fails says why on its row: key rejected, rate limited, request refused, or network. **Retry** (per row, or **Retry N failed lookups**) asks again for just those files, also after a reload, since the review is saved as it changes. Every other row keeps its match, edits and selection. A pill beside the source picker shows when a provider is pausing or has rejected the key. Logs record status codes, never queries or file names |
| Keyboard review | **Commands** in the top bar, or **?**, opens a palette for the focused card, in your language. In match results: **j** / **k** move between cards, **a** accepts (confirms and includes), **x** leaves a file out, **p** marks it for later, **c** compares alternatives, **e** edits and **f** changes the filter. Keys do nothing while you type in a field or a dialog is open. Each key can be changed in the palette, and the choice is kept in this browser. Rename is available only from the palette and still shows its preview first |
| Backup and restore | **Settings → Backup and restore** saves the app's own records, never your videos: catalog, decisions, field choices, aliases, saved reviews, watched folders, history and undo copies. API keys are included only if you tick them. **Review restore** checks the file before anything is restored: it refuses a backup that was changed, and shows the version, the media folders it refers to and each store's records now and after. A restore waits until no files are being changed, and saves the current state first so it can be undone |
| Update metadata without renaming | **Update metadata…** beside Write selected NFOs changes only the fields you tick (title, studio, performers, date, tags, description) for the selected matches, and never moves a file. **Preview** shows each file's value now and after, for the NFO and the embedded tags, and how much a remux would write. **Apply** runs exactly what was previewed. A value that would not change is not written. Locked fields keep their value. The rest of the NFO stays as it is, including extra studios, genres, actor portraits and elements other tools added |
| Saved reviews | Each scan's review — files, matches, alternatives, edits and selection — is saved as you work and survives a refresh or restart; **Continue review** reopens it. A file changed since the review was saved loses its old match, and two tabs saving the same review are told rather than overwriting each other |
| Watched folders | Settings → **Watched folders** checks chosen folders every 30 seconds; a new video waits in the **Inbox** beside Scan once it has stopped changing for a minute, so a download still in progress is never picked up. Nothing is renamed until you review the inbox. An unplugged drive or share is shown as unavailable and its inbox is kept |
| Match cache | Confirmed matches are remembered (by content hash) — rescans are instant and skip the API; **Re-match** forces a refresh |
| Incremental rescan & duplicates | A catalog tracks organised files so re-scans skip them; same-content duplicates are detected |
| Output name on every card | Each matched card shows the final file name your active template/preset would produce — labeled **Output**, updating live as you change the template, presets, flat mode or performer order — so you see exactly what Rename will do before clicking it |
| Confidence bands & review queue | High / Medium / Low colour bands + filters to batch-confirm strong matches and focus on the ambiguous middle |
| Naming templates | 6 built-in + fully custom (default: Simple — `{performer} - {scene} ({site})`) with a **live preview** and unknown-variable warnings; the Performer preset leads the *file name* with the performer, and the preview warns when "No subfolders" would drop `{performer}` from the name |
| Metadata write modes | **Remux + NFO** (default), **Remux only**, **Smart in-place** (`mkvpropedit`/`AtomicParsley`), **Embedded only**, **Sidecars only** (`.nfo` + poster), **NFO only**, or **Poster only** |
| Clear stale metadata | Optional Settings toggle: embedding starts from a blank slate instead of merging over the file's existing tags — for files that arrived with wrong or dated embedded metadata. Audio/subtitle language tags are always kept |
| NFO sidecars | Kodi/Jellyfin/Plex-compatible `.nfo` with synopsis, provider link, fanart backdrop, actor thumbnails, runtime and stream details |
| In-app updates | A dismissible banner announces new releases (even in long-lived tabs); desktop builds download, sha256-verify and install the update from inside the app. A release that publishes no SHA-256 checksum for the package is never downloaded or installed automatically; the card links to the release page instead. The checksum comes from the same GitHub release, so it proves the file is what that release published, not who published it. A **Check for updates** button in Settings queries GitHub on demand (30s rate floor; honest found / up-to-date / unreachable feedback; respects `AMM_UPDATE_CHECK=0`) |
| Drag & drop | Drop files or folders directly onto the browser window |
| Natural sorting | The file browser and scan lists sort the way humans read: `2 Alex` before `10 Brandi`, case-insensitive — not the raw ASCII order. Renames and embeds process in the same order |
| Embed queue panel | During metadata embedding, a self-managing queue above the Rename Results shows every file's live state (queued → embedding → ✓/⚠/✕) with its size, the job's running time, a real per-file progress bar (ffmpeg's own progress feed + copy-back byte counting — never a fake timer) and the failure reason inline — for batch renames and Manual Edit saves alike; it appears and collapses by itself — open only when something needs attention |
| Themes | Three built-in themes — **Legacy**, **Dark**, **Light** — switchable in Settings |
| Settings UI | Add API keys, pick language & theme in the browser — no config file editing required |
| Compact fusion toolbar | Brand, source/action/metadata/conflict, naming template and the scan bar live in one dense three-row panel (~60% less chrome than before) — rarely-used template chips and presets tuck behind "+N" toggles |
| 6 languages | English, German, French, Spanish, Portuguese, Japanese |
| History & per-row revert | Every action is logged; move/copy/hardlink/symlink can each be reverted individually |
| Docker | Single-container, named volume, PUID/PGID support |
| Native Linux | Self-installing AppImage + `.deb`/`.rpm` packages — no Python required; `ffmpeg`, `mkvpropedit` and `AtomicParsley` ship bundled |

---

## What's New in v1.16.0

**Signing in**

- **The app now asks for a password.** A Docker or server install used to be open to anyone who could reach its port unless `AMM_API_TOKEN` was set. Every browser now gets a sign-in page. The password is made on first start and printed once in the log (`docker logs adult-media-manager 2>&1 | grep "Sign-in password"`); change it under **Settings → Access password**. Lost it? Delete `password.json` in the data folder and restart. The desktop app is not asked.
- **`AMM_API_TOKEN` is for scripts now.** Browsers no longer ask for it, and existing browser sign-ins end once. A reverse proxy that does its own login can turn the password off with `AMM_ALLOW_UNAUTHENTICATED=1`.
- **Plain HTTP is called out.** Opened from another device without HTTPS, the sign-in page says the connection can be read. See [DEPLOYMENT.md](DEPLOYMENT.md#5-authentication).

**Matching**

- **Wrong first guesses no longer rename themselves.** Candidates from the provider are now compared with each other, not taken in the order they arrive. Only High matches and ones you confirmed before start ticked; Medium matches, near-ties and matches with something against them (another part number, a different date, two scenes sharing a fingerprint) wait for your tick and say why.
- **Unmatched files offer the closest scenes found**, so you can pick one instead of starting a manual search.
- **A file that already knows its scene is looked up by its ID.** An NFO or catalog record with a provider ID is asked for directly, before any search by name.
- **Names the app wrote read back correctly**, with every built-in template, and a search that finds nothing is tried once more with fewer words.
- **Optional second source.** A new switch in Settings, off by default, asks the other provider when the chosen one finds nothing. Settings shows how often it was asked, matched and confirmed.
- **Automatic matches are checked again once after this upgrade.** Choices you confirmed are kept.
- **"Write All NFOs" is now "Write selected NFOs"** and follows the ticks.

**Speed**

- **A perceptual hash is computed once per file version** and kept even when the provider finds nothing; results appear per batch of 40 instead of at the end.
- **Large reviews stay responsive.** Output names appear on every row (it was the first 500), only the card you change is redrawn, an idle review costs nothing, and "Show all" builds cards as you scroll.
- **Rescans and watched folders do less.** With "skip organised", unchanged organised files are not read again. A watched folder is only re-examined where something changed, with a full look every ten minutes, and one over 50,000 files is covered a slice at a time.
- **Saving the match cache no longer stalls other requests.**

**Security**

- **Metadata embedding can't be redirected** by a folder swapped for a link, which completes the protection started in v1.14.1.
- **Requests are size-limited**, wrong passwords are counted per address, and `/api/health` tells a caller who is not signed in only that the server is up.
- **The bundled `docker-compose.yml` drops every capability the container does not need.** If you copied the capability list from the older guide, add `DAC_READ_SEARCH`: without it a changed `PUID` or `PGID` can no longer take over the data folder.
- **The Docker image no longer carries leftover bytecode from the build machine**, and the desktop app moves to Electron 42.11.18.

**New options, all off by default:** `AMM_PHASH_GROUPED` (the same hash with a fifth of the FFmpeg runs), `AMM_TPDB_SEND_YEAR` and `AMM_TPDB_SEND_HASH` (extra hints for ThePornDB's filename parser). These three are trials: try them on a few files first.

**Known limitations:** the first-start password stays in the container log until you change it; desktop updates are verified against the GitHub release, not signed separately; the new matching rules were tested on written cases, not measured on a large labelled library.

---

## What's New in v1.15.0

- **No more arm64 builds.** From this release on, Adult Media Manager ships for x86_64 (amd64) only: the Docker image, and the AppImage, `.deb` and `.rpm`. On arm64, such as a Raspberry Pi or an ARM NAS, stay on v1.14.1 by pulling `aiulian25/adult-media-manager:1.14.1`; `latest` no longer runs there.
- **The data folder is closed to other users.** At startup the app sets its data folder to 0750, so other accounts on the machine can't read your rename history (your file names), saved reviews or frames from your videos. You and your `PGID` group keep access. If another account must read your media, keep the media outside the data folder.
- **Sign-ins are private.** `sessions.json`, new in v1.14.1, could be read by other local users, which would let them test guesses at a weak `AMM_API_TOKEN`. Only its owner can read it now, and the copy v1.14.1 wrote is fixed at startup.
- **NFO, poster and duplicate changes can't be redirected.** Like renames and undos in v1.14.1, writing sidecars and resolving duplicates now act through the folders they checked, so a folder swapped for a link at the wrong moment can't make them write or delete outside your media folders.
- **FFmpeg updated** to the November 30 build of 8.1, heading for 8.1.4, with about 50 robustness fixes in the code that reads media files.

---

See the [releases page](https://github.com/aiulian25/adult-media-manager/releases) for full notes on every version.

## API Keys

Two databases are supported. Both are free. You need at least one.

### ThePornDB (TPDB) — recommended

The primary and most comprehensive database.

1. Create a free account at **[theporndb.net](https://theporndb.net/)**
2. After login, click your username (top-right) → **API Keys**
3. Copy your key — it looks like: `abc123def456...`

> API access is free for personal use. A small monthly subscription unlocks higher rate limits.

### StashDB — optional, completely free

Community-maintained database with strong coverage of indie and clip-site content.

1. Register at **[stashdb.org/register](https://stashdb.org/register)**
   - **Invite code:** `3bf7c4b8-b7a6-45b8-a8a6-8b38c10b8fa6`
2. After login, click your username (top-right) → copy the **API Key**
3. It's a long JWT token starting with `eyJ...`

---

## Quick Start — Docker

### 1. Get the files

```bash
git clone https://github.com/aiulian25/adult-media-manager.git
cd adult-media-manager
```

### 2. Configure

Edit `.env` and set at minimum:

```env
AMM_PORT=8887          # port the UI will be on
PUID=1000              # your user ID: run  id -u
PGID=1000              # your group ID: run  id -g

# Optional — you can also add keys via the Settings page in the UI
TPDB_API_KEY=your_tpdb_key_here
STASHDB_API_KEY=your_stashdb_key_here
```

### 3. Add your media path

Edit `docker-compose.yml` and add a volume for your media:

```yaml
volumes:
  - adult-media-manager-data:/data
  - /mnt/nas/videos:/mnt/nas/videos   # ← your actual path
```

> Use the **same path** inside the container as on the host — this lets you enter absolute paths in the UI without translation.

### 4. Start

```bash
docker compose up -d
```

Open **http://localhost:8887** (or your configured port). The bundled `docker-compose.yml` publishes the port on this machine only; to use AMM from other devices, set `AMM_BIND=0.0.0.0` in `.env` (see [Environment Variables](#environment-variables-docker)).

### Signing in

Every browser is asked for the app's password. The app makes the password itself on its first start and prints it once in the log:

```bash
docker logs adult-media-manager 2>&1 | grep "Sign-in password"
```

Change it under **Settings → Access password**; a new one needs at least 12 characters with a lowercase letter, an uppercase letter, a digit and a symbol, and changing it signs every other device out. Five wrong passwords in a row earn a one-minute wait for the address they came from. Only a hash of the password is stored, in `password.json` in the data folder, and it never goes into a backup. Lost it? Delete that file and restart the container: a new password is printed.

A browser on the same machine as the server is asked too. The desktop app is not. Scripts can send `AMM_API_TOKEN` instead of signing in.

AMM serves plain HTTP. Used from other devices without a TLS reverse proxy in front, the password and the sign-in cookie cross the network unencrypted, which is only acceptable on a network where you trust every device. See [DEPLOYMENT.md](DEPLOYMENT.md#5-authentication).

### 5. Add API keys (alternative to editing `.env`)

Click **Settings** in the top-right of the UI. Enter your keys and click **Save**. Keys take effect immediately — no restart needed. Keys set in `.env` always take priority over saved keys.

---

## Native Linux Packages

No Docker required. Ships a self-contained Python 3.12 runtime — no system Python dependency — and its own ffmpeg and ffprobe. They need glibc 2.28 or newer: Debian 10, Ubuntu 18.10, Fedora 29, RHEL 8 or later.

### AppImage (recommended — no root required)

1. Download `Adult.Media.Manager-1.16.0.AppImage`
2. Make it executable:
   ```bash
   chmod +x Adult.Media.Manager-1.16.0.AppImage
   ```
3. Double-click it (or run it from the terminal)

**On first launch it self-installs:**
- Copies itself to `~/.local/bin/adult-media-manager.AppImage`
- Installs the icon in `~/.local/share/icons/hicolor/`
- Creates a desktop entry so it appears in your app launcher

The AppImage is fully self-contained: Python, `ffmpeg`/`ffprobe`, `mkvpropedit` and `AtomicParsley` are all bundled — nothing needs to be installed on the host.

From that point, launch it from your application menu. The original downloaded file can be deleted.

### .deb Package (Debian / Ubuntu / Mint)

```bash
sudo apt install ./adult-media-manager_1.16.0_amd64.deb
```

Launch **Adult Media Manager** from your application menu, or:

```bash
/opt/Adult\ Media\ Manager/adult-media-manager --no-sandbox
```

### .rpm Package (Fedora / RHEL / openSUSE)

Requires [RPM Fusion](https://rpmfusion.org/) enabled for the `ffmpeg` / `mkvtoolnix` media tools (used as fallback — the package also ships its own bundled copies):

```bash
sudo dnf install ./adult-media-manager-1.16.0.x86_64.rpm
```

Remove with `sudo dnf remove adult-media-manager`.

**API keys in native installs:** Use the **Settings** page inside the app. Keys are stored in `~/.local/share/adult-media-manager/settings.json`.

---

## Usage Guide

### Basic Workflow

```
Scan → Match → Review → Rename
```

1. **Scan** — Enter a folder path, drag & drop files/folders onto the window, or click **Browse** (on the AppImage/deb this opens your native file chooser — pick multiple files *or* folders at once). Enable **Recursive** to include subfolders. Click **Scan**. On a large library the folders are listed first ("Listing folders…"); then files appear while the rest are still being read, and you can untick them as they come. A **Stop** button appears so you can halt a long scan and keep whatever was found so far; **Match** waits until the scan ends. Enable **Skip organized** to exclude files AMM has already processed (incremental rescan). The review is saved as you go (the line under the scan bar says where); **Continue review** brings back a saved one, and **Inbox** reviews new arrivals from your watched folders.

2. **Match** — Select a datasource (TPDB or StashDB) and click **Match**. Matches stream in with confidence scores, thumbnails, and performers. The app first tries **fingerprint** lookups (OSHash / perceptual hash) — those show a **Fingerprint hit** or **Perceptual match** badge. Previously confirmed matches are served instantly from the local cache (**Cached** / **Confirmed** badges); tick **Re-match** to ignore the cache and re-query the API. Cards appear while the rest are still being matched; you can review, untick, edit or remove them meanwhile, and they are put in scan order when the run ends. While matching is running the **Match** button becomes **Cancel** — stop a long run at any time and keep the matches already found. **Rename** waits until matching ends.

3. **Review** — Confidence is shown as **High / Medium / Low** colour bands. Use the filter bar to view only the *review* (ambiguous middle), *high*, *confirmed*, or *unmatched* items, and **Select high-confidence** to batch-confirm strong matches at once. Only High matches and ones you confirmed before start ticked. A match that another scene fits almost as well, that shares its fingerprint with a second scene, or whose title, date or part number disagrees says why beside its score and waits for you to tick it. Rename, **Write selected NFOs** and **Update metadata…** act on the ticked rows only. An unmatched file still offers the closest scenes it found. Files already organised (via `.nfo` sidecar) appear in a collapsed section and are skipped by default. To edit by hand, open **Manual edit** — you can paste a **StashDB** or **ThePornDB** scene URL and click **Fetch** to auto-fill all fields.

4. **Choose a template** — Pick a preset or type a custom template. A **live preview** shows the resulting path as you type, and unknown `{variables}` are flagged before you commit.

5. **Rename** — Pick the **Metadata** write mode and an **Action**, then click **Rename**:
   - **Action:** TEST *(preview only — always try first)* · MOVE · COPY · HARDLINK *(same filesystem)* · SYMLINK
   - **Metadata:** **Remux — file + .nfo** *(default — FFmpeg rewrite + sidecar)* · **Remux only** · **Both — file + .nfo** *(instant `mkvpropedit`/`AtomicParsley` in-place tagging where possible)* · **Embedded only** · **Sidecars only** · **NFO only** · **Poster only** — see [Metadata Write Modes](#metadata-write-modes)

Metadata is written in the background after the files move; a progress banner tracks it and survives a page refresh. A `.nfo` sidecar is written alongside each file for Kodi/Jellyfin/Plex.

### Metadata Write Modes

| Mode | What it does | When to use |
|---|---|---|
| **Remux — file + .nfo** *(default)* | Rewrites the container with FFmpeg, tags embedded, **and** writes a `.nfo` | Works for nearly every format — maximum player compatibility |
| **Remux only (in file)** | Same FFmpeg rewrite, no `.nfo` | Embedded tags without sidecar clutter |
| **Both — file + .nfo** | Tags MKV via `mkvpropedit` / MP4 via `AtomicParsley` **in place** (no remux), falls back to FFmpeg, plus `.nfo` | Large files / slow NAS — near-instant, minimal bandwidth |
| **Embedded only (in file)** | In-place tags (remux fallback), no `.nfo` | Container tags only |
| **Sidecars only (.nfo + poster)** | Writes the `.nfo` and the scene's `-poster.jpg`, leaves the video untouched | Players that read sidecars (Jellyfin/Plex/Kodi); avoids rewriting files |
| **NFO only (no poster)** | Writes just the `.nfo` | Refreshing metadata without touching artwork |
| **Poster only** | Downloads just the scene's `-poster.jpg`, replacing an existing one | Filling in or refreshing posters on an organized library |

**Remux — file + .nfo**, **Both** and **Sidecars only** download the poster too, and a poster that can't be downloaded marks the file's row with the reason. A file whose name already matches the template stays where it is and still gets what the mode writes, so with **Move** and the same template, **NFO only** and **Poster only** write sidecars for files you organized earlier.

The toolbar picker applies to the current session; the persistent default is set in **Settings → Default metadata write**.

### Review Queue & Confidence

Each match shows a colour-coded confidence band (High ≥ 80 · Medium 50–79 · Low < 50; a high score that rests on little evidence, such as the title and duration alone, shows as Medium) plus provenance badges (**Fingerprint hit** or **Perceptual match**, which are strong hints rather than proof and go to review when several scenes share the fingerprint or the file's details disagree, **Cached**, **Confirmed**). The filter bar lets you triage at scale: batch-confirm the **high** band, then spend your attention on the **review** band. Confirming or renaming a match records it in the cache so a future rescan trusts it automatically.

### Drag & Drop

Drop files or folders directly onto the browser window at any time.

- **Native app (AppImage/deb):** real filesystem paths are read directly — works for any location on your system.
- **Docker/browser:** the path shown is the browser's virtual path. Edit it to match the actual container mount path if needed (e.g. `/mnt/nas/videos/folder`), then click **Scan**.

### Settings

Click **** (top-right) to open Settings. There you can set your **interface language** (6 supported), **colour theme** (Purple Night, Midnight Teal), the default **metadata write mode**, and the **performer order in names** — *Female performers first* (default) puts women at the front of every generated name and NFO, *Keep the source's order* leaves names exactly as TPDB/StashDB return them. You can also manage API keys; each key row shows its current status:

- **Saved** — key stored in the app's settings file
- **Set via environment** — key comes from `.env` / shell environment (read-only in UI)
- **Not configured** — no key set

### Hardlinks, symlinks and tags

A file that shares its data with another path (created with the Hardlink or Symlink action, or already hardlinked, for example a seeding copy) never gets tags written into it, in any embed mode. Tagging it would either change the other copy or silently turn the link into a full separate file. The NFO sidecar is still written, as its own separate file, unless the mode skips sidecars. The queue row shows a warning saying so. For an independently tagged file, use the **Copy** action.

A remux copies every stream as it is: video, audio, subtitles, attachments such as fonts, cover art and chapters, with their languages and flags. The result is checked before it replaces your file. If a stream can't be kept in that container, for example a camera's data track in an MP4, nothing is dropped or converted: the file stays unchanged, its row says why, and the `.nfo` is still written when the mode includes one. Use **Both** or **Embedded only** to tag that file in place.

Tags are written into the file only when its container can hold them and the file really is that format, checked with `ffprobe` rather than trusted from the extension. MKV, WebM, MP4, MOV, F4V, AVI, WMV, ASF, FLV, NUT and Ogg can. MPEG-PS (`.mpg`, `.vob`), MPEG-TS (`.ts`, `.m2ts`), MXF, DV and 3GP can't hold them, the app has no writer for RealMedia, WTV, DVR-MS, NSV, AMV, raw streams and similar formats, and a file whose extension doesn't match its content isn't converted. Such a file is never changed: with an NFO mode its row says the NFO carries the metadata, and **Embedded only** and **Remux only** refuse it before renaming, in the preview too.

Each NFO and poster is written atomically. If it replaces an existing one, the old copy is kept so **Revert** can bring it back; a new one is removed by Revert. A sidecar that is a symlink the app didn't create is left alone, and the file's row says so. Tags embedded in the video itself aren't reverted.

Smart mode on MKV files keeps tags it doesn't manage (custom tags, other-language titles, track tags and chapters) and only updates the fields it writes.

### History & Undo

Click **History** to see every action AMM has performed. Each move/copy/hardlink/symlink row has its own **Revert** button — a move is moved back; a copy/link deletes the created file and leaves the original untouched. (Embedded tags and `.nfo` sidecars are not removed by a revert.)

Revert only acts on the file the operation actually produced. If that file has changed since, or deleting it would remove the only remaining copy, the revert is refused and the file is left alone. A renamed video and its sidecars revert together, and you are told if only some came back. **Undo Last** only looks at moves; use a row's **Revert** for copies and links. Copy and link records from before this check (v1.12.16 and earlier) can't prove which file they created, so they aren't deleted; remove those copies by hand if you no longer want them.

---

## Naming Templates

### Built-in Templates

| Template | Example output |
|---|---|
| Site-Focused | `Brazzers/2024/Brazzers.2024-01-15.Hot.Scene.1080p.mp4` |
| Performer-Focused | `Jane Doe/Brazzers.2024-01-15.Hot.Scene.1080p.mp4` |
| Studio-Organised | `Brazzers/Jane Doe/2024-01-15.Hot.Scene.mp4` |
| Simple | `Jane Doe - Hot Scene (Brazzers).mp4` |
| Multi-Performer | `Brazzers/Jane Doe, John Smith/2024-01-15.Hot.Scene.mp4` |
| Dated Folders | `2024/01/Brazzers.Jane.Doe.Hot.Scene.mp4` |

### Template Variables

| Variable | Description | Example |
|---|---|---|
| `{site}` | Site / studio name | `Brazzers` |
| `{performer}` | First performer | `Jane Doe` |
| `{performers}` | All performers, comma-separated | `Jane Doe, John Smith` |
| `{scene}` | Scene title | `Hot Scene` |
| `{date}` | Full date YYYY-MM-DD | `2024-01-15` |
| `{year}` | Year | `2024` |
| `{month}` | Month (zero-padded) | `01` |
| `{day}` | Day (zero-padded) | `15` |
| `{quality}` | Resolution label | `1080p`, `4K` |
| `{vf}` | Video codec | `x264`, `HEVC` |
| `{source}` | Source type | `WEB-DL` |
| `{group}` | Release group | `XLF` |
| `{duration}` | Runtime in whole minutes | `42min` |
| `{code}` | Studio's canonical scene code (StashDB) | `SPE028_s04` |
| `{ext}` | File extension | `mp4`, `mkv` |

### What the preview promises

- **The preview is the plan.** A rename runs with the conflict policy (Auto-number, Skip existing, Fail), template, flat setting and **Max performers** it was previewed with, in every chunk of a large batch. Changing the toolbar while the preview is open or the batch is running changes only the next batch. A resumed batch keeps the policy it started with.
- **The preview shows what each policy will do.** With **Fail**, a target that already exists is reported in the preview, not only when the rename runs.
- **The previews follow Max performers too.** The toolbar example, the name on each card and a manual save's rename all use it. A preview overtaken by a newer one is never shown.
- **A file is never given a made-up name.** If the file-name part of the template has no letter or digit once unusable characters are removed, the file is refused with the reason, in the preview and in the rename. This covers a template like `***`, an empty `{scene}` in `{site}/{scene}`, or `{performers} - {scene}` with nothing to fill it, and nothing is moved. A folder part that comes out empty is simply left out.
- **A manual save** that can't produce a name still saves the metadata, and says why it did not rename.

---

## Privacy & Security

- **API keys** — stored in `.env` (Docker) or `~/.local/share/adult-media-manager/settings.json` (native); never returned in API responses
- **Path validation** — every path is checked against an allowlist of permitted roots before any file operation; paths outside the allowlist are rejected with 403
- **Fingerprint contribution is opt-in** — by default AMM only *reads* from TPDB/StashDB. A ThePornDB lookup sends the file's name (never its folders), and a StashDB lookup the file's hashes. `AMM_TPDB_SEND_HASH=1` (off by default) adds the file's OSHash to a ThePornDB lookup. The second-source setting (off by default) sends the same lookups to the other provider for files the first could not resolve. The "Contribute fingerprints" toggle (Settings, off by default) is the only feature that uploads anything to keep: content hashes (OSHash/pHash) + duration of scenes you confirm, to stashdb.org, under your StashDB account. Never file names, paths, or personal data
- **NAS / FUSE safety** — metadata embedding uses a 3-phase commit: FFmpeg writes to a local staging area, the result is verified, then atomically swapped into place — no partial writes land on your network share
- **Do not commit `.env`** — it contains your API keys; add it to `.gitignore` if you fork this repo
- **Reproducible dependencies** — `requirements.lock` pins every Python dependency (the full transitive tree) to an exact version *and* its sha256 hashes. Both build paths install it with `pip --require-hashes`: the Docker image (`Dockerfile`) and the deb/rpm/AppImage bundle (`prepare-build.sh`). Two builds of the same commit therefore contain the same Python dependency set, and a new or compromised upstream release can never enter a build silently. That covers the Python packages, the standalone Python of the desktop builds and the pinned ffmpeg, all checked against sha256 values in the repository. The Docker base image and its Debian packages (`apt-get upgrade`, mkvtoolnix, AtomicParsley), and the mkvtoolnix/AtomicParsley copies a desktop build takes from its build machine, are not pinned. Every build therefore writes a manifest of what it actually shipped: each tool's source, version and sha256, plus the installed Debian packages in Docker. It lands in `/app/build-manifest.json` in the image and `resources/bundled-tools/build-manifest.json` in the desktop packages. `GET /api/tools` (needs the API token, like the rest of the API) reports each tool's version and whether it is the copy that build shipped (`origin: shipped`) or another one, such as a system fallback. `tools/verify-release.py` checks that `package.json`, `package-lock.json` and the `Dockerfile` carry one version and, before `npm run build`, that every staged binary is built for x86_64. **Bumping a dependency is a deliberate act:** edit the version in `requirements.lock` (and the matching line in `requirements.txt`), refresh that package's `--hash` block from PyPI, then rebuild — `prepare-build.sh` keys its package cache off the lock, so the desktop bundle rebuilds automatically.

---

## REST API

| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/api/scan` | Scan a directory or comma-separated file list (non-streaming) |
| `POST` | `/api/scan-session` → `GET` `/api/scan-stream` | Cancellable streaming scan (live results, stoppable) |
| `POST` | `/api/match` | Match scanned files against TPDB / StashDB |
| `POST` | `/api/match-session` → `GET` `/api/match-stream` | Streaming match with live progress (SSE) |
| `POST` | `/api/stashdb/scene` | Resolve a StashDB scene URL / UUID to full metadata |
| `POST` | `/api/tpdb/scene` | Resolve a ThePornDB scene URL / slug to full metadata |
| `POST` | `/api/preview-paths` | Preview templated output paths (no filesystem changes) |
| `POST` | `/api/rename` | Execute rename (test / move / copy / hardlink / symlink) |
| `GET` | `/api/embed-status/{job_id}` | Poll background metadata embed progress |
| `POST` | `/api/save-manual-metadata` | Save manually entered metadata (NFO + optional embed) |
| `POST` | `/api/write-nfo` | Write a `.nfo` sidecar for a matched file |
| `POST` | `/api/extract-thumbnails` | Generate candidate thumbnails for a file |
| `GET` | `/api/thumbnail/{stem}/{file}` | Serve a generated thumbnail |
| `GET` | `/api/catalog/stats` | Catalog totals (tracked / organised / confirmed / duplicates) |
| `GET` | `/api/catalog/duplicates` | Groups of files sharing the same content fingerprint |
| `GET` | `/api/history` | List action history |
| `POST` | `/api/history/undo` | Undo the most recent move that can still be reverted |
| `POST` | `/api/history/revert` | Revert a specific history entry by id |
| `GET` | `/api/browse` | Server-side directory browser |
| `GET` | `/api/templates` | List naming templates + valid variables |
| `GET` / `POST` / `DELETE` | `/api/tags` | Manage the user tag list |
| `GET` / `POST` | `/api/search-sites`, `/api/known-sites` | Studio/site autocomplete |
| `GET` | `/api/settings` | Get language/theme + API key status (key values never returned) |
| `POST` | `/api/settings` | Save language, theme, and API keys |
| `GET` | `/api/health` | Health check |

---

## Environment Variables (Docker)

Every variable below is passed into the container by `docker-compose.yml` when you set it in `.env`; one left unset uses the default shown. The desktop app reads the same names from the environment it is started in, except `AMM_API_TOKEN`, `AMM_ALLOWED_HOSTS` and `AMM_EXTRA_ROOTS`, which it manages itself, and the Docker-only `PUID`, `PGID`, `UMASK`, `AMM_FIX_MEDIA_OWNERSHIP`, `AMM_PORT` and `AMM_BIND`. The log line `settings from the environment:` at startup lists what the app actually received; keys and the token show only as `set`. The full list is `app/backend-options.json`.

| Variable | Default | Description |
|---|---|---|
| `TPDB_API_KEY` | *(blank)* | ThePornDB API key |
| `STASHDB_API_KEY` | *(blank)* | StashDB API key |
| `AMM_PORT` | `8887` | Host port for the web UI |
| `AMM_BIND` | `127.0.0.1` | Host address `docker-compose.yml` publishes the port on. The default is this machine only; set `0.0.0.0` for other devices |
| `AMM_API_TOKEN` | *(empty)* | Access token for scripts, sent as `X-AMM-Token` or `Authorization: Bearer`. Browsers sign in with the app's password instead (see [Signing in](#signing-in)). Desktop builds generate their own on each launch |
| `AMM_ALLOW_UNAUTHENTICATED` | `0` | Set `1` to turn the password sign-in off, for a reverse proxy that does its own login. With no token either, anyone who can reach the port can use the app |
| `AMM_ALLOWED_HOSTS` | *(empty)* | Comma-separated domain names the app is served under. Only needed with `AMM_ALLOW_UNAUTHENTICATED=1` and no `AMM_API_TOKEN`; IP addresses, `localhost`, single-word names and `.local` names always work |
| `AMM_ARTWORK_ALLOWED_HOSTS` | *(empty)* | Comma-separated host names on a local network that artwork may be fetched from. Without them, posters come only from public internet addresses, up to 20 MB, and must be images |
| `PUID` | `1000` | User ID the app runs as, and the owner of `/data`. Must be a whole number above 0, or the container stops at startup |
| `PGID` | `1000` | Group ID the app runs as. Same rule as `PUID` |
| `AMM_FIX_MEDIA_OWNERSHIP` | `0` | Set `1` to give each mounted media folder itself, never the files inside it, to `PUID:PGID` at startup. Otherwise media ownership is left alone and the log warns about any folder the app can't write to |
| `DATA_DIR` | `/data` | Persistent data directory (history, settings, catalog, cache, embed staging). At startup the app closes it to other users (mode 0750): the owner and the `PGID` group keep access. Keep media outside it if another account must read them |
| `AMM_SCAN_PROBE_DURATION` | `1` | Probe each video's duration at scan time (`ffprobe`) to sharpen match scoring. Set `0` to skip on very large libraries / slow mounts |
| `AMM_SCAN_WORKERS` | `8` | How many files a scan processes in parallel (clamped 1–16). Scanning is dominated by per-file `ffprobe`/hashing, so this is the main scan-speed knob — measured on 200 files: `1` → 8.1 s, `2` → 4.2 s, `8` → 1.9 s. Lower it to `2`–`4` on a NAS that slows down under parallel access. A rescan reuses durations the catalog already holds, so unchanged files cost no probe at all |
| `AMM_SCAN_PHASH` | `0` | Compute a perceptual hash (pHash) per scanned video so the Duplicates view can group **re-encodes** of the same scene (not just byte-identical copies). With the default `AMM_PHASH_ALGO=sprite` this decodes 25 frames per file with `ffmpeg` (one frame with the legacy `frame` algorithm) — much slower scans, so it is opt-in (`1` to enable). Left off, a StashDB match still computes the hash for a file that needs it, and keeps it |
| `AMM_FETCH_POSTERS` | `1` | On an API-matched rename, download the scene poster next to the video as `<name>-poster.jpg` (referenced by the `.nfo`) so Jellyfin/Plex show it. Set `0` for zero-egress deployments (no server-side image fetch). Manually chosen posters are copied locally and unaffected |
| `AMM_MATCH_CACHE_MAX` | `50000` | Max entries in the persistent match cache (`match_cache.json`). `0` = unlimited. Confirmed matches are never evicted |
| `AMM_EMBED_CONCURRENCY` | `3` | Parallel metadata embeds (clamped 1–8). Remux is I/O-bound — raise only if your storage isn't saturated at 3. On a NAS whose throughput collapses under parallel readers (common with SMB/CIFS), `1` finishes a batch *sooner* than `4`. **Also settable in ⚙ Settings → "Files embedded at the same time"**, which is the only route on the deb/rpm/AppImage builds; setting it here pins the value and makes the UI control read-only |
| `AMM_EMBED_STAGING` | `$DATA_DIR/embed-tmp` | Staging directory for remux work files. Point it at a tmpfs/RAM disk (see the commented block in `docker-compose.yml`) so remuxes write at memory speed; only the final verified copy touches your media storage. Each running embed reserves its file's size here and waits for a free slot when staging is oversubscribed, so size it ≥ largest file × concurrency. AMM works in its own `amm-staging/` folder inside this directory and only removes work files left by a run that has ended; nothing else there is touched. Work files from v1.12.16 or earlier (named like `tmpab12cd34.mp4`) are listed in the startup log rather than deleted, so remove those yourself |
| `AMM_DATE_TOLERANCE_DAYS` | `7` | How many days apart a file's date and a scene's date may be and still score as a date match |
| `AMM_HISTORY_MAX` | `10000` | Max entries kept in `history.json`. `0` = unlimited |
| `AMM_EXTRA_ROOTS` | *(blank)* | Extra colon-separated paths to add to the scan/browse allowlist (e.g. `/mnt/a:/mnt/b`) |
| `AMM_MKVPROPEDIT` / `AMM_ATOMICPARSLEY` | *(auto)* | Override paths to the in-place tagging binaries used by **Smart** mode (auto-resolved on PATH / bundled in packages) |
| `AMM_ALLOW_MULTIWORKER` | `0` | Acknowledge a multi-worker deployment (AMM is single-worker by design; see DEPLOYMENT.md) |
| `AMM_UPDATE_CHECK` | `1` | Ask GitHub (at most once per 24 h) whether a newer release exists and show it in Settings. Set `0` for zero-egress deployments — no update request is ever made |
| `AMM_PHASH_ALGO` | `sprite` | pHash algorithm. `sprite` = stash-compatible 5×5 multi-frame hash — matches StashDB's stored PHASH fingerprints so **re-encodes** get perceptual fingerprint matches (25 frame extracts per file). `frame` = the old single-frame hash. Previously stored pHashes are algorithm-specific; a re-scan with pHash enabled refreshes them per file |
| `AMM_PHASH_GROUPED` | `0` | Trial. `1` takes the sprite hash's 25 frames with 5 FFmpeg runs of 5 seek points each instead of 25 runs. The frames, and so the hash, are identical; only FFmpeg's start-up work drops (about a third to a half less time on local test clips). Any failure, and any file with more than one video stream, uses one run per frame as before |
| `AMM_TPDB_SEND_YEAR` | `0` | Trial. `1` sends the release year with the file name on a ThePornDB lookup, when the name carries a whole release date. If nothing comes back, the name is asked about again alone |
| `AMM_TPDB_SEND_HASH` | `0` | Trial. `1` also sends the file's OSHash (a hash of its size and first and last 64 KB) on a ThePornDB lookup, so ThePornDB can recognise the file itself. Off by default because it is extra data leaving your machine. Never the path or the folders |

---

## Troubleshooting

**"Path not found" or "Access denied" on scan**
- **Docker:** check the path is mounted in `docker-compose.yml` using the exact same path inside and outside the container, and that it sits under an allowed root. Other locations need `AMM_EXTRA_ROOTS`. Every route enforces this, not only Browse.
- **Native:** any absolute path works, except AMM's own data files.

**Drag & drop shows wrong path (Docker)**
- The browser reports its virtual path (e.g. `/VideoFile.mp4`). Edit the scan path field to the actual container mount path and click **Scan**.

**Metadata not embedding**
- FFmpeg must be installed. Docker bundles it. The `.deb` package lists it as a dependency. For the AppImage, install FFmpeg on your system: `sudo apt install ffmpeg`.
- **Smart in-place mode** uses `mkvpropedit` (MKV) and `AtomicParsley` (MP4). These ship in Docker and the `.deb`, and are bundled in the AppImage; if missing, Smart mode automatically falls back to the FFmpeg remux, so the result is identical.

**Embedding seems stuck / "interrupted"**
- Metadata is embedded in the background after files move. The progress banner re-attaches after a page refresh and survives brief server hiccups. If the server restarted mid-embed, the `.nfo` sidecars are already written; re-run the embed for any files that still need it.

**Container reported unhealthy during big renames / embeds**
- Fixed since v1.12.10: large file copies (rename phase, remux commit) and thumbnail extraction used to block the app's event loop, so `/api/health` couldn't answer within Docker's 10s HEALTHCHECK window. They now run in worker threads and the health endpoint answers in milliseconds even mid-batch.

**UI looks unchanged after an update**
- Fixed since v1.12: the server now sends `Cache-Control: no-cache` on all UI assets and the desktop app clears its renderer cache on the first launch after a version change, so the interface always matches the installed version. Coming from v1.12 or older, do one hard refresh (Ctrl+Shift+R in a browser tab; desktop fixes itself on restart) and it won't happen again.

**No results from TPDB / StashDB**
- Verify your API key in **Settings** — the badge shows whether the key is saved or env-managed.
- Test connectivity from Docker: `docker exec adult-media-manager curl -s https://theporndb.net/api/health`

**Permission denied on renamed files**
- Set `PUID`/`PGID` in `.env` to match the owner of your media (`id -u` / `id -g`), then check the startup log for a `not writable` warning.
- Upgrading with a `PUID` other than 1000? Older versions ran as 1000 regardless, so folders they created inside your library may still belong to 1000. Fix those once on the host: `sudo chown -R PUID:PGID /path/to/folder`.

**"Another operation is working on this file"**
- The file is still being renamed, tagged or restored. Try again when the queue has finished with it.

**"Last run was interrupted"**
- The app stopped while changing files. Nothing is retried automatically. Files that need checking are listed by `GET /api/operations/interrupted`: `completed`, `pending`, `metadata_pending` (renamed, metadata not written) or `uncertain` (look at both paths yourself).

**Container won't start**
- Check logs: `docker compose logs -f`

---

## Development Checks

Run every offline check from a fresh checkout. No services, API keys, real media or settings are needed; tests use temporary files and an empty data directory.

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.lock
npm ci --ignore-scripts
npm run check
```

Each check prints `PASS`, `FAIL` or `SKIP`, and the command fails on any `FAIL`. A missing Chrome (or `CHROME_PATH`), `puppeteer-core`, `ffmpeg`, `mkvtoolnix` or `atomicparsley` shows as `SKIP`. `npm run check:ci` treats every `SKIP` as a failure.

`prepare-build.sh` runs the same gate first and stops if it fails. GitHub Actions runs it on Python 3.11 and 3.12, and `release-smoke.yml` builds the Docker image and tests it. To test an image yourself:

```bash
IMAGE=<image> USE_REPO_ENTRYPOINT=0 tests/docker/test_identity.sh
```

Put new tests in `tests/test_*.py` and new guards in `tools/*-check.py` or `tools/*-check.js`; the gate finds them by name.

---

## License

MIT — see [LICENSE](LICENSE).

**Age restriction:** For adults (18+) only. Use only with legally obtained content. Always respect content creator rights.

---

## Acknowledgements

- [ThePornDB](https://theporndb.net/) — adult content metadata API
- [StashDB](https://stashdb.org/) — community-maintained adult scene database
- [FastAPI](https://fastapi.tiangolo.com/) — Python web framework
- [Electron](https://www.electronjs.org/) — native Linux packaging
- [FFmpeg](https://ffmpeg.org/) — metadata embedding and transcoding
