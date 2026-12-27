# 🚀 Deployment Guide - Adult Media Manager

Advanced deployment scenarios, security hardening, and production best practices.

---

## 📋 Table of Contents

1. [Production Deployment](#production-deployment)
2. [Reverse Proxy Setup](#reverse-proxy-setup)
3. [Security Hardening](#security-hardening)
4. [Network Configuration](#network-configuration)
5. [Backup & Recovery](#backup--recovery)
6. [Performance Tuning](#performance-tuning)
7. [Monitoring](#monitoring)
8. [Troubleshooting](#troubleshooting)

---

## 🌐 Production Deployment

> ⚠️ **Run a single worker.** Adult Media Manager keeps match sessions and
> metadata-embedding job progress in process-local memory, so it must run as one
> worker process. The Docker image (entrypoint pins `--workers 1`) and the
> deb/AppImage builds already do this. **Do not** set `WEB_CONCURRENCY` /
> `AMM_WORKERS` above 1 or launch `uvicorn`/`gunicorn` with multiple workers —
> matching and embed-progress would break. Scale by running separate instances
> for separate libraries rather than adding workers. (See review item P7 /
> the shared-store refactor R2 if true horizontal scaling is ever needed.)

### Docker Compose Production Configuration

The bundled `docker-compose.yml` is the reference; this is the same setup with resource
limits and reduced privileges. The app listens on `AMM_PORT` (default `8887`) inside and
outside the container, and keeps its state in the named volume `adult-media-manager-data`.

<!-- tested: production-compose (tests/test_documented_config.py) -->
```yaml
services:
  adult-media-manager:
    image: aiulian25/adult-media-manager:latest
    container_name: adult-media-manager
    restart: unless-stopped
    ports:
      # Localhost only. For other devices set AMM_BIND=0.0.0.0; browsers then sign in.
      - "${AMM_BIND:-127.0.0.1}:${AMM_PORT:-8887}:${AMM_PORT:-8887}"
    environment:
      - AMM_PORT=${AMM_PORT:-8887}
      - PUID=${PUID:-1000}
      - PGID=${PGID:-1000}
      - TPDB_API_KEY=${TPDB_API_KEY:-}
      - AMM_API_TOKEN=${AMM_API_TOKEN:-}
    volumes:
      - adult-media-manager-data:/data
      - /mnt/media:/mnt/media   # same path inside and outside
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    cap_add:   # the entrypoint fixes /data ownership as root, then switches to PUID:PGID
      - CHOWN
      - DAC_READ_SEARCH
      - SETGID
      - SETUID
    deploy:
      resources:
        limits:
          cpus: '2'
          memory: 1G
        reservations:
          memory: 256M
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "5"
    healthcheck:
      test: ["CMD-SHELL", "curl -fsS http://localhost:$${AMM_PORT}/api/health || exit 1"]
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 20s
      start_interval: 2s

volumes:
  adult-media-manager-data:
```

### Building from Source

```bash
git clone https://github.com/aiulian25/adult-media-manager.git
cd adult-media-manager
docker build -t adult-media-manager:local .
```

Then set `image: adult-media-manager:local` in `docker-compose.yml` and run
`docker compose up -d`.

---

## 🔒 Reverse Proxy Setup

### Nginx

```nginx
server {
    listen 443 ssl http2;
    server_name amm.yourdomain.com;

    ssl_certificate /etc/ssl/certs/amm.crt;
    ssl_certificate_key /etc/ssl/private/amm.key;

    # Security headers
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;
    add_header X-Frame-Options "SAMEORIGIN" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-XSS-Protection "1; mode=block" always;
    add_header Referrer-Policy "no-referrer" always;

    # Client body size for large file operations
    client_max_body_size 0;

    location / {
        proxy_pass http://127.0.0.1:8887;
        proxy_set_header Host $host;   # same-origin checks compare against it
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        # Scan and match progress stream as server-sent events. The app already
        # sends X-Accel-Buffering: no; these keep the connection open meanwhile.
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_connect_timeout 600;
        proxy_send_timeout 600;
        proxy_read_timeout 600;
    }
}

# Redirect HTTP to HTTPS
server {
    listen 80;
    server_name amm.yourdomain.com;
    return 301 https://$server_name$request_uri;
}
```

### Traefik

```yaml
services:
  adult-media-manager:
    image: aiulian25/adult-media-manager:latest
    container_name: adult-media-manager
    networks:
      - traefik
    environment:
      - TPDB_API_KEY=${TPDB_API_KEY:-}
      - AMM_API_TOKEN=${AMM_API_TOKEN:-}   # optional, for scripts
    volumes:
      - adult-media-manager-data:/data
      - /mnt/media:/mnt/media
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.amm.rule=Host(`amm.yourdomain.com`)"
      - "traefik.http.routers.amm.entrypoints=websecure"
      - "traefik.http.routers.amm.tls=true"
      - "traefik.http.routers.amm.tls.certresolver=letsencrypt"
      - "traefik.http.services.amm.loadbalancer.server.port=8887"
      
      # Security headers
      - "traefik.http.middlewares.amm-headers.headers.stsSeconds=31536000"
      - "traefik.http.middlewares.amm-headers.headers.stsIncludeSubdomains=true"
      - "traefik.http.middlewares.amm-headers.headers.contentTypeNosniff=true"
      - "traefik.http.middlewares.amm-headers.headers.browserXssFilter=true"
      - "traefik.http.middlewares.amm-headers.headers.frameDeny=true"
      - "traefik.http.routers.amm.middlewares=amm-headers"

networks:
  traefik:
    external: true

volumes:
  adult-media-manager-data:
```

### Caddy

```caddyfile
amm.yourdomain.com {
    # Streams server-sent events (scan/match progress) without buffering.
    reverse_proxy localhost:8887

    # Security headers
    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains"
        X-Frame-Options "SAMEORIGIN"
        X-Content-Type-Options "nosniff"
        X-XSS-Protection "1; mode=block"
        Referrer-Policy "no-referrer"
    }

    # TLS
    tls your-email@domain.com
}
```

Behind any of these proxies browsers sign in with the app's password; see
[Authentication](#5-authentication).

---

## 🔐 Security Hardening

### 1. API Key Management

**Never expose your API key:**
```bash
# Store in secure environment file
echo "TPDB_API_KEY=your_secure_key" > .env
chmod 600 .env  # Owner read/write only
```

**Rotate keys periodically:**
- Generate new key at ThePornDB every 6-12 months
- Update `.env` file
- Recreate the container so it reads the new value: `docker compose up -d` (`restart` keeps the old environment)

### 2. Network Security

**Internal Network Only:**
```yaml
# Bind to localhost only (the bundled docker-compose.yml default)
ports:
  - "127.0.0.1:8887:8887"  # Only accessible from host
```

**VPN Access:**
```yaml
# Use with WireGuard/OpenVPN
networks:
  vpn:
    external: true
```

**Firewall Rules (UFW):**
```bash
# Allow only from VPN subnet
sudo ufw allow from 10.0.0.0/24 to any port 8887
sudo ufw deny 8887
```

Docker publishes ports through its own iptables rules, which UFW does not see. Binding to
`127.0.0.1` or a VPN address (`AMM_BIND`) is the reliable way to limit who can connect.

### 3. File System Security

**Read-Only Media Mounts:** a folder that is only scanned and matched can be mounted
`:ro`. Renames, moves, embedding and duplicate resolution in it will then fail, and the
container says so at startup ("not writable").
```yaml
volumes:
  - /mnt/media:/mnt/media:ro
```

**Data volume:** `/data` lives in the named volume `adult-media-manager-data`. The
entrypoint gives it to `PUID:PGID` at startup. On the host it sits under Docker's own
directory, which only root can read. It holds API keys saved in Settings, so treat backups
of it as secret too.

### 4. Container Security

**Non-root runtime:** the image has no `USER` line on purpose. The entrypoint starts as
root only to give `/data` to `PUID:PGID` and check the media mounts, then switches to
`PUID:PGID` with `gosu` before the app starts. The app itself never runs as root. To never
start as root, run with `user: "1000:1000"` (or `docker run --user`). `/data` must then
already belong to that user, and `PUID`/`PGID` no longer apply.

**Limit Capabilities:** the root start needs exactly `CHOWN`, `DAC_READ_SEARCH`, `SETGID`
and `SETUID`, and the bundled `docker-compose.yml` sets them. With `cap_drop: ALL` alone
the container exits with `failed switching to "1000:1000": operation not permitted`.
Without `DAC_READ_SEARCH` a changed `PUID` or `PGID` leaves `/data` with its previous
owner, because the folder is closed to everyone else and root can then no longer read it.
```yaml
security_opt:
  - no-new-privileges:true
cap_drop:
  - ALL
cap_add:
  - CHOWN
  - DAC_READ_SEARCH
  - SETGID
  - SETUID
```
With `user: "1000:1000"`, `cap_drop: ALL` needs no `cap_add`.

**AppArmor/SELinux:**
```yaml
security_opt:
  - apparmor=docker-default
  # or
  - label:type:container_runtime_t
```

### 5. Authentication

The API can move, copy and delete files inside your media directories, so anything that can reach the port can do that too. The bundled `docker-compose.yml` publishes on `127.0.0.1` for this reason. To reach AMM from other devices, set:

```bash
AMM_BIND=0.0.0.0
```

**Browsers sign in with the app's password.** AMM makes it on its first start and prints it once in the log (`docker logs adult-media-manager 2>&1 | grep "Sign-in password"`). Change it under Settings → Access password: a new one needs at least 12 characters with a lowercase letter, an uppercase letter, a digit and a symbol, and changing it signs every other device out. Five wrong passwords in a row earn a one-minute wait for the address they came from. Only a scrypt hash is kept, in `/data/password.json`, readable by its owner only and never part of a backup. If the password is lost, delete that file and restart: a new one is printed. The browser keeps an HttpOnly cookie, for 30 days or until it closes if "Keep this device signed in" is unticked. A browser on the server's own machine is asked too.

**Over plain HTTP, anyone on the network path can read the password and the cookie.** AMM itself serves HTTP only. Opening it to other devices with `AMM_BIND=0.0.0.0` and nothing in front means that every sign-in sends the password unencrypted, and every request after it sends a cookie that works for 30 days. Whoever captures either can move and delete files in your media folders. That is acceptable only on a network where you trust every device, such as a wired home network or a VPN. On Wi-Fi shared with guests, across the internet, or anywhere else, put a reverse proxy with TLS in front (see [Reverse Proxy Setup](#reverse-proxy-setup)) and keep `AMM_BIND` at `127.0.0.1`. The proxy must pass `X-Forwarded-Proto: https`, which is how AMM knows to mark the cookie so that a browser never sends it over HTTP; the Nginx example sets it, and Caddy and Traefik send it by default.

**Scripts use a token.** Set `AMM_API_TOKEN=$(openssl rand -hex 32)` and send it as `X-AMM-Token: <token>` or `Authorization: Bearer <token>`. Nothing is served without a credential. `/api/health` stays open for health checks and then says only that the server is up. The token travels with every request, so the paragraph above applies to it as well.

**A proxy that does its own login** can turn the password off with `AMM_ALLOW_UNAUTHENTICATED=1`. Then, without a token, anyone who can reach the port can use the app, and requests naming an unknown domain are refused to block DNS rebinding: add `AMM_ALLOWED_HOSTS=amm.example.com`.

Requests from another website are refused in every case. Keep the proxy's `proxy_set_header Host $host` so same-origin checks work.

**Artwork downloads.** Posters are fetched only from public internet addresses: a URL whose host resolves to this machine, the local network, a link-local or cloud metadata address, or any other non-public range is skipped, and so is anything over 20 MB or not an image. If your artwork really is served from a local host, name it:

```bash
AMM_ARTWORK_ALLOWED_HOSTS=images.lan,nas.local   # comma-separated host names
```

**Or add Basic Auth with Nginx:**
```nginx
location / {
    auth_basic "Restricted";
    auth_basic_user_file /etc/nginx/.htpasswd;
    proxy_pass http://127.0.0.1:8887;
}
```

Generate password file:
```bash
htpasswd -c /etc/nginx/.htpasswd admin
```

---

## 🌍 Network Configuration

### Multi-Network Setup

```yaml
services:
  adult-media-manager:
    networks:
      - frontend  # Web access
      - backend   # Storage access
      
networks:
  frontend:
    driver: bridge
  backend:
    driver: bridge
    internal: true  # No internet access
```

### NFS/SMB Mounts

**NFS Mount:**
```bash
# On host
sudo mount -t nfs nas.local:/media /mnt/media

# In docker-compose.yml
volumes:
  - /mnt/media:/media
```

**CIFS/SMB Mount:**
```bash
# On host
sudo mount -t cifs //nas/media /mnt/media -o username=user,password=pass,uid=1000,gid=1000

# Or use systemd mount
cat /etc/systemd/system/mnt-media.mount
```

**Docker Volume with NFS:**
```yaml
volumes:
  media:
    driver: local
    driver_opts:
      type: nfs
      o: addr=nas.local,rw
      device: ":/media"
```

---

## 💾 Backup & Recovery

### What to Back Up

Everything AMM knows lives in `/data`: the named volume `adult-media-manager-data` with the
bundled Compose file. Compose prefixes it with the project name, usually the folder name,
as in `adult-media-manager_adult-media-manager-data`. The scripts below find it from the
container.

| In `/data` | What it is | If lost |
|---|---|---|
| `settings.json` | Settings saved in the UI, **including API keys** | Re-enter settings and keys |
| `password.json` | Hash of the sign-in password (never in an app backup) | A new password is printed at the next start |
| `history.json` | Rename history and undo (a JSON array of entries) | Undo is gone |
| `sidecar-backups/` | Originals of NFO/artwork files AMM replaced | Undo cannot restore them |
| `catalog.db` | Tracked files, fingerprints, confirmed matches | Rescan; confirmations are gone |
| `operations.db` | File operations in progress or interrupted | Interrupted work is not reported |
| `jobs.db` | Metadata-embedding job progress | Progress of past jobs |
| `review_sessions.db` | Saved reviews: files, matches, edits and selection | Unfinished reviews |
| `watch.db` | Watched folders and their inbox | The folder list; the inbox refills as files are seen again |
| `performer_aliases.json`, `site_aliases.json` | Aliases you taught it | Re-teach them |
| `user_tags.json`, `known_sites.json`, `performer_images.json` | Your tags, sites and chosen images | Re-create them |
| `match_cache.json` | Provider answers already fetched | Re-fetched, using API quota |
| `field_choices.json` | Per-field sources, locks and their history | Fields follow the match again; locks are gone |
| `thumbnails/` | Previews and posters picked in the editor | Regenerated; picks are gone |
| `embed-tmp/` | Work files of running embeds | Nothing — skip it |

Also keep `.env` and `docker-compose.yml`. `.env` holds API keys and the API token.
Backups do not include your media; nothing in `/data` can undo a rename, move, delete
or embed that has already happened on your media.

### Backup from the app

**Settings → Backup and restore** makes the same kind of copy without stopping the
container.
- **What it contains:** every database and JSON store in the table above, `history.json`
  and `sidecar-backups/`, written to `/data/backups/`. **Download** saves one elsewhere.
- **What it leaves out:**
  - `thumbnails/` and `embed-tmp/`, so posters picked in the editor are not in it.
  - The API keys in `settings.json`, unless **Include API keys** is ticked. Such a backup
    holds them in plain text.
- **Restoring:** **Review restore** checks the file first, and refuses it if anything in
  it was changed, added or removed since it was made. The review then lists:
  - the version that made it;
  - the media folders it refers to, and whether they exist here;
  - each store's records now and after.

  **Restore** runs only while no files are being changed. It saves the current state as a
  `before-restore-…` backup first, and puts that state back if the restore fails.
- **Deleting:** backups are kept until you delete them in the list.

To move to another machine, download a backup, add it there with **Add a backup file…**,
review it, and restore. The script below stays the way to copy everything, `thumbnails/`
included, or to recover a container that will not start.

### Backup Script

The SQLite databases and the JSON files change together while AMM works, so a copy taken
while it runs can mix states. The script stops the container for as long as `tar` takes,
then starts it again, even if the copy fails. Run it from the folder with
`docker-compose.yml`:

<!-- tested: backup-script (tests/test_documented_config.py) -->
```sh
#!/bin/sh
# backup-amm.sh — copy AMM's state while it is briefly stopped.
set -eu
CONTAINER="${CONTAINER:-adult-media-manager}"
IMAGE="${IMAGE:-aiulian25/adult-media-manager:latest}"
BACKUP_DIR="${BACKUP_DIR:-$HOME/amm-backups}"
STAMP="$(date +%Y%m%d_%H%M%S)"
VOLUME="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "$CONTAINER")"
[ -n "$VOLUME" ] || { echo "No volume is mounted at /data in $CONTAINER" >&2; exit 1; }

mkdir -p "$BACKUP_DIR"
docker stop "$CONTAINER" >/dev/null
trap 'docker start "$CONTAINER" >/dev/null' EXIT
docker run --rm --entrypoint sh -v "$VOLUME":/data:ro -v "$BACKUP_DIR":/backup "$IMAGE" -c \
    'tar -czf "/backup/$1" -C /data --exclude=./embed-tmp . && chown "$2" "/backup/$1" && chmod 600 "/backup/$1"' \
    sh "amm-data-$STAMP.tar.gz" "$(id -u):$(id -g)"
if [ -f .env ]; then install -m 600 .env "$BACKUP_DIR/env-$STAMP"; fi
echo "Backup written: $BACKUP_DIR/amm-data-$STAMP.tar.gz"
```

Set `IMAGE` to the tag you run, so no other image is pulled. **Cron**, daily at 3 AM, from
the Compose folder:
```bash
0 3 * * * cd /path/to/adult-media-manager && ./backup-amm.sh >> "$HOME/amm-backup.log" 2>&1
```
Old archives are kept until you remove them, for example with
`find ~/amm-backups -name 'amm-data-*.tar.gz' -mtime +30 -delete`.

### Restore

Restoring replaces everything in `/data` with the archive. The script first saves the
current state as `amm-data-before-restore-*.tar.gz`, in case it was the wrong archive:

<!-- tested: restore-script (tests/test_documented_config.py) -->
```sh
#!/bin/sh
# restore-amm.sh /path/to/amm-data-YYYYMMDD_HHMMSS.tar.gz
set -eu
ARCHIVE="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
CONTAINER="${CONTAINER:-adult-media-manager}"
IMAGE="${IMAGE:-aiulian25/adult-media-manager:latest}"
BACKUP_DIR="${BACKUP_DIR:-$HOME/amm-backups}"
STAMP="$(date +%Y%m%d_%H%M%S)"
VOLUME="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "$CONTAINER")"
[ -n "$VOLUME" ] || { echo "No volume is mounted at /data in $CONTAINER" >&2; exit 1; }
[ -f "$ARCHIVE" ] || { echo "No such archive: $ARCHIVE" >&2; exit 1; }

mkdir -p "$BACKUP_DIR"
docker stop "$CONTAINER" >/dev/null
trap 'docker start "$CONTAINER" >/dev/null' EXIT
docker run --rm --entrypoint sh -v "$VOLUME":/data:ro -v "$BACKUP_DIR":/backup "$IMAGE" -c \
    'tar -czf "/backup/$1" -C /data . && chown "$2" "/backup/$1" && chmod 600 "/backup/$1"' \
    sh "amm-data-before-restore-$STAMP.tar.gz" "$(id -u):$(id -g)"
docker run --rm --entrypoint sh -v "$VOLUME":/data -v "$(dirname "$ARCHIVE")":/restore:ro "$IMAGE" -c \
    'find /data -mindepth 1 -delete && tar -xzf "/restore/$1" -C /data' sh "$(basename "$ARCHIVE")"
echo "Restored $ARCHIVE (previous state: $BACKUP_DIR/amm-data-before-restore-$STAMP.tar.gz)"
```

At startup the container gives the restored files to `PUID:PGID`. Restore `.env` by
copying the `env-*` file back if it changed.

**Rehearse a restore** without touching the real data, in a throwaway volume:
```bash
docker volume create amm-restore-test
docker run --rm --entrypoint tar -v amm-restore-test:/data -v "$HOME/amm-backups":/backup:ro \
    aiulian25/adult-media-manager:latest -xzf /backup/amm-data-YYYYMMDD_HHMMSS.tar.gz -C /data
docker run -d --name amm-restore-test -v amm-restore-test:/data -p 127.0.0.1:8899:8887 \
    aiulian25/adult-media-manager:latest
curl -fsS http://127.0.0.1:8899/api/health
docker rm -f amm-restore-test && docker volume rm amm-restore-test
```

### Upgrades and Rollback

Back up before every upgrade. A new version may upgrade the format of `catalog.db` and the
other stores when it starts, and an older version is not guaranteed to read them. To roll
back, run the old image tag and restore the backup taken before the upgrade. Changes made
to your media since then (renames, moves, embedded metadata) stay as they are.

---

## ⚡ Performance Tuning

### Resource Limits

```yaml
deploy:
  resources:
    limits:
      cpus: '4'        # Increase for large batches
      memory: 2G       # More memory for API caching
    reservations:
      cpus: '1'
      memory: 512M
```

### API Rate Limiting

ThePornDB has rate limits. For large collections:
```python
# In app/api/tpdb.py (if modifying)
# Add delay between requests
await asyncio.sleep(0.5)  # 2 requests per second
```

Provider answers are already cached in `match_cache.json` (size: `AMM_MATCH_CACHE_MAX`).

---

## 📊 Monitoring

### Health Checks

`/api/health` answers without signing in, and then says only that the server is up:
```bash
curl http://localhost:8887/api/health
```
```json
{"status": "healthy"}
```
Signed in, or with the API token, it also reports the version, which providers have a
key and which tools were found:
```bash
curl -H "X-AMM-Token: $AMM_API_TOKEN" http://localhost:8887/api/health
```
```json
{"status": "healthy", "version": "1.16.0", "tpdb_configured": true, "stashdb_configured": false,
 "tools": {"ffmpeg": true, "ffprobe": true, "mkvpropedit": true, "atomicparsley": true}}
```

### Container Logs

```bash
# View logs
docker-compose logs -f adult-media-manager

# Last 100 lines
docker-compose logs --tail=100 adult-media-manager

# Filter for errors
docker-compose logs adult-media-manager | grep ERROR
```

### Resource Usage

```bash
# Container stats
docker stats adult-media-manager

# Disk usage of /data
docker exec adult-media-manager du -sh /data
```

---

## 🐛 Troubleshooting

### Container Won't Start

**Check logs:**
```bash
docker-compose logs adult-media-manager
```

**Common issues:**
- Port 8887 already in use: set another `AMM_PORT` in `.env`
- `PUID`/`PGID` is not a whole number: the log says which one and what to set
- `failed switching to "1000:1000": operation not permitted`: `cap_drop: ALL` without
  `cap_add: [CHOWN, SETUID, SETGID]` (see [Container Security](#4-container-security))

A missing `TPDB_API_KEY` does not stop the container; the log warns, and ThePornDB lookups
fail until a key is set in `.env` or Settings.

### Permission Issues

```bash
# The container fixes /data itself at startup. To repair it by hand:
docker exec -u 0 adult-media-manager chown -R "$PUID:$PGID" /data

# Check the identity the app runs as (should match PUID:PGID)
docker exec adult-media-manager sh -c "awk '/^[UG]id:/{print \$1, \$2}' /proc/1/status"

# See which media folders it can't write to
docker logs adult-media-manager 2>&1 | grep "not writable"
```

The container never changes media ownership on its own. Set `PUID`/`PGID` to the owner of your media, or set `AMM_FIX_MEDIA_OWNERSHIP=1` to give each mounted folder itself, not its contents, to `PUID:PGID`. Starting with `docker run --user` skips all of this: that identity is used and `PUID`/`PGID` do not apply.

### API Connection Failed

```bash
# Test from container
docker exec adult-media-manager curl -I https://theporndb.net

# Test DNS
docker exec adult-media-manager nslookup theporndb.net

# Check firewall
sudo iptables -L -n | grep 443
```

### Performance Issues

**Slow matching:**
- Reduce batch size (match 50-100 files at a time)
- Check network latency to TPDB
- Increase memory limit

**High CPU usage:**
- Normal during scanning/matching
- Reduce concurrent operations
- Check for infinite loops in logs

### Damaged History or Settings

`history.json` is a JSON array of entries; `settings.json` is a JSON object. To check
them in place:
```bash
docker exec adult-media-manager python3 -m json.tool /data/history.json > /dev/null && echo "history OK"
docker exec adult-media-manager python3 -m json.tool /data/settings.json > /dev/null && echo "settings OK"
```
If one is damaged, run the backup script first, so the damaged file is kept, then restore
the last good archive ([Restore](#restore)). Do not replace the file by hand: undo needs
its entries.

---

## 🔄 Updates & Maintenance

### Updating the Container

```bash
# Back up first (see Backup & Recovery), then:
docker compose pull
docker compose up -d
```

Keep the previous image until the new version has run for a while: pin the tag you run
(`image: aiulian25/adult-media-manager:1.12.16`) so rolling back is a one-line change, and
remove old images only with `docker image rm <tag>`, not `docker image prune -a`.

### Store Sizes

Every store bounds itself, so none needs manual compaction:
- History keeps the newest `AMM_HISTORY_MAX` entries (default 10000; `0` keeps all).
- The provider cache keeps `AMM_MATCH_CACHE_MAX` entries.
- The Library window has buttons to clear the match cache and the thumbnails.

Finished jobs and settled operations are removed from `jobs.db` and `operations.db` by the
app itself.

---

## 📞 Support & Resources

- **GitHub Issues:** [Report bugs](https://github.com/aiulian25/adult-media-manager/issues)
- **TPDB API Status:** [status.theporndb.net](https://status.theporndb.net)
- **Docker Docs:** [docs.docker.com](https://docs.docker.com)

---

## ⚖️ Legal Considerations

1. **Content Ownership:** Only organize legally obtained content
2. **Privacy:** Protect your collection with proper access controls
3. **API Terms:** Respect ThePornDB's Terms of Service
4. **Local Laws:** Ensure compliance with local regulations
5. **Copyright:** Do not distribute or share organized metadata

---

**Remember:** This tool is for personal use only. Always respect content creators and copyright holders.
