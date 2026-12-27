# MMEX Web Reports

A read-only, self-hosted web viewer for encrypted **Money Manager Ex (`.mmb`)** databases. View your **Official MMEX Standard Reports** (`moneymanagerex/general-reports`) and **in-database Custom Reports (`REPORT_V1`)** on iPad, phone, or desktop browsers—without ever modifying or locking your `.mmb` file.

---

## Key Features
- **100% Read-Only & Sync-Safe:** Copies your `.mmb` file into RAM (`/dev/shm`) per request, unlocks it with SQLCipher (`v4`/`v3` auto-detect), runs queries with `PRAGMA query_only = ON;`, and immediately deletes the temporary copy.
- **Official MMEX Standard Reports:** Bundles the latest `moneymanagerex/general-reports` catalog (`standard_reports/`) with local `ChartNew.js`, `sorttable.js`, and `master.css`.
- **Custom Reports (`REPORT_V1`):** Runs your database's SQL + sandboxed Lua (`record:get`/`set`, `result:set`) + `htmltmpl` templates.
- **MMEX Date Selector:** Supports MMEX's 28 predefined date ranges, your database's `INFOTABLE_V1` financial year start, and any custom `REPORTING_RANGE` saved in `SETTING_V1`.

---

## Option 1: Docker Compose (Recommended for Self-Hosting & Synced Databases)

This is the easiest way to run MMEX Web Reports on a home server, NAS, or VPS while keeping your `.mmb` file synced from your desktop or mobile MMEX app.

### 1. Sync your `.mmb` database to a host folder
Because MMEX Web Reports mounts your folder **read-only (`:ro`)** and reads a temporary copy in RAM per request, it will **never lock or conflict** with your sync tool.

Pick any sync method to place your `.mmb` file in a folder on the host (for example `/srv/mmex-data/my_finances.mmb`):
- **Syncthing / Nextcloud / Dropbox / OneDrive:** Sync your desktop MMEX folder to `/srv/mmex-data` on your server.
- **Scheduled `rsync` (cron every 15 minutes):**
  ```bash
  */15 * * * * rsync -az user@desktop:/path/to/mmex/my_finances.mmb /srv/mmex-data/
  ```

### 2. Configure `docker-compose.yml`
Edit [`docker-compose.yml`](docker-compose.yml) to point `MMB_PATH` and the volume mount to your synced folder:
```yaml
services:
  mmex-reports:
    build: .
    container_name: mmex-reports
    restart: unless-stopped
    ports:
      - "8085:8000"
    environment:
      - MMB_PATH=/data/my_finances.mmb
      # Set to true if serving behind an HTTPS reverse proxy (Caddy, Nginx, Traefik)
      - SECURE_COOKIES=false
    volumes:
      - /srv/mmex-data:/data:ro
    tmpfs:
      - /dev/shm:size=64m
```

### 3. Start & Open in Browser
```bash
docker compose up -d --build
```
Open `http://<your-server-ip>:8085` on your computer, iPad, or phone and unlock with your `.mmb` database password.

> **Security Tip:** On a trusted LAN or Tailscale/WireGuard VPN, plain HTTP works out of the box. If exposing to the public internet, put it behind an HTTPS reverse proxy and set `SECURE_COOKIES=true`.

---

## Option 2: Local Installation (Python `.venv`)

### 1. Install Dependencies
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
```

### 2. Try It with the Sample Database (Optional)
Generate a sample encrypted `database.mmb` (password: `demo1234`) with 4 accounts, 6 months of transactions, a custom DB date range, and 6 custom `REPORT_V1` reports:
```bash
./script/reset_sample_db.sh
```

### 3. Start the Server
```bash
# Uses ./database.mmb by default, or pass your own .mmb path:
./script/start.sh /path/to/your_database.mmb
```
- Open `http://localhost:8000` (or `http://<this-machine-ip>:8000` from another device on your network).
- Press `Ctrl+C` in the terminal anytime to stop the server cleanly.

---

## Updating Official MMEX Standard Reports
When `moneymanagerex/general-reports` publishes a new release on GitHub, refresh your bundled standard reports with:
```bash
./script/sync_mmex_reports.sh               # pulls the latest GitHub release
./script/sync_mmex_reports.sh --tag v2.0.3  # or pin a specific release tag
```

---

## Development & Testing
```bash
# Syntax & shell check
.venv/bin/python -m compileall -q app script tests && bash -n script/*.sh

# Run full pytest suite
.venv/bin/pytest -v
```
