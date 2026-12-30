# MMEX Web Viewer

A read-only, self-hosted web viewer for encrypted **Money Manager Ex (`.mmb`)** databases. View your **Official MMEX Standard Reports** (`moneymanagerex/general-reports`) and **in-database Custom Reports (`REPORT_V1`)** on iPad, phone, or desktop browsers—without ever modifying or locking your `.mmb` file.

---

## Screenshots

| Unlock & Database Browser | MMEX Dashboard Landing Page |
|---|---|
| ![Unlock and Database Browser](docs/screenshots/01-unlock-browser.png) | ![MMEX Dashboard Landing Page](docs/screenshots/09-dashboard.png) |

| Bank Account Register | Credit Card & Usage Bar |
|---|---|
| ![Bank Account Register](docs/screenshots/02-bank-transactions.png) | ![Credit Card Register](docs/screenshots/03-credit-card-usage.png) |

| Transaction Details Modal | Scheduled Transactions & Modal |
|---|---|
| ![Transaction Details Modal](docs/screenshots/04-transaction-details-modal.png) | ![Scheduled Transactions Modal](docs/screenshots/05-scheduled-transactions-modal.png) |

| Native MMEX Report & Chart | Custom SQL + Lua Report (GRM) |
|---|---|
| ![Native Report with ApexCharts](docs/screenshots/06-native-report-chart.png) | ![Custom GRM Report](docs/screenshots/07-custom-grm-report.png) |

| Multi-User OIDC Admin | iPad Responsive Layout |
|---|---|
| ![Multi-User OIDC Admin](docs/screenshots/10-multiuser-admin.png) | ![iPad Responsive View](docs/screenshots/08-ipad-responsive.png) |

| Exported Custom GRM Google Charts | |
|---|---|
| ![Fixed vs Variable Trends](docs/screenshots/11-custom-grm-charts.png) | |

---

## Key Features
- **MMEX Desktop-Aligned Options / Settings Modal (`OPTIONS.svg`):** Click the top-bar gear icon (to the left of the user pill) to view or edit all 8 MMEX Desktop `v1.9.5` settings tabs (**General**, **View**, **Dashboard**, **Transactions**, **Attachments**, **Network**, **PocketBase**, and **Other**) plus **Navigator and account types** (`NAVIGATOR_SETTINGS`). Supports **[OK]**, **[Apply]** (per-tab save), and **[Cancel]**, writing back in exact MMEX Desktop formats to `INFOTABLE_V1` (`.mmb`/`.emb`) and `SETTING_V1` (`mmexini.db3`, auto-created if missing), or automatically falling back to read-only mode when `SETTINGS_EDIT_ENABLE=false` or the data volume is mounted `:ro`.
- **MMEX Desktop-Aligned Dashboard Landing Page:** Opens directly on the **Dashboard** (`NAV_HOME.svg` at the top of the sidebar, honoring `INFOTABLE_V1.NAVIGATOR_SETTINGS` visibility/label) with a sticky **Total Net Worth** bar, grouped account balance tables (`Checking`, `Credit Card`, `Cash`, `Loan`, `Term`), **Stocks**, **Assets**, **Currency Exchange Rates**, **Income vs. Expenses** ApexCharts bar chart (`HOMEPAGE_INCEXP_RANGE` / `HOMEPAGE_INCEXP_DAYS`), **Upcoming Transactions** (14-day window with overdue highlights), **Top Withdrawals: 1 Month Ago to Date**, and **Transaction Statistics**. Respects `SHOW_RECONCILED_IN_HOME_PAGE`, `IGNORE_FUTURE_TRANSACTIONS_HOMEPAGE`, `VIEW_ACCOUNTS`, `HTMLSCALE`, and `HOME_PAGE_STATUS` section toggles (`[-]`/`[+]`), with clickable links to accounts, stocks, assets, and scheduled transactions.
- **100% Read-Only & Sync-Safe:** Copies your `.mmb` file into RAM (`/dev/shm`) per request, unlocks it with SQLCipher (`v4`/`v3` auto-detect), runs queries with `PRAGMA query_only = ON;`, and immediately deletes the temporary copy.
- **Responsive UI & Loading Feedback:** Mobile/iPad-friendly layout with collapsible sidebar, full-screen loading veil during database unlock, and non-flickering (150ms debounced) content-pane loading veil when switching accounts or reports.
- **Read-Only Scheduled Transactions Viewer:** Displays **Scheduled Transactions** (`RECURRING.svg`) above **Bank Accounts** in the left sidebar (honoring `NAVIGATOR_SETTINGS`), using saved `LIST_SCHEDULED` columns (`mmexini.db3`), MMEX `FOLLOW_UP`/`RUN`/`RUN_AUTO` row icons, `USER_COLOR1..7` coloring, click-to-sort headers, column resizing, bottom Category/Notes infobar, and a side-by-side read-only **Scheduled Transaction Details** + **Transaction Details** modal.
- **Read-Only Account Transactions & Portfolio Viewers:** Displays all 8 built-in MMEX account sections in the left sidebar — **Bank Accounts** (`SAVINGS_NORMAL.svg`), **Credit Card Accounts** (`CC_NORMAL.svg`), **Cash Accounts** (`CASH_NORMAL.svg`), **Loan Accounts** (`LOAN_ACC_NORMAL.svg`), **Term Accounts** (`TERM_NORMAL.svg`), **Stock Portfolios** (`STOCKS_NORMAL.svg`, with nested **Cash Ledger**), **Share Accounts** (`STOCKS_NORMAL.svg`, honoring `HIDE_SHARE_ACCOUNTS`), and **Assets** (`ASSET_NORMAL.svg`) (plus `ACCOUNT_CLOSED.svg` for closed accounts) above **Reports** — honoring DB `NAVIGATOR_SETTINGS` ordering/visibility and automatically hiding empty sections. Opens a read-only virtual-scrolling transaction register (`wxLC_VIRTUAL` parity across all matching rows, auto-scrolled to the latest bottom row on ascending sort) with no add/edit/delete or scheduled-future toggle, using your exact desktop columns & sort from `mmexini.db3` (`LIST_TRANS1`/`LIST_TRANS2`/`LIST_TRANS3`), Credit Card **Available Credit** & utilization bar (`CREDITLIMIT > 0`), `CHECKING_RANGE` Period presets, DB-saved per-account & per-section filters (`CHECK_FILTER_DEDICATED_<id>`, `CHECK_FILTER_ALL`, `CHECK_FILTER_ID_ADV_<id>`, `USE_PER_ACCOUNT_FILTER`, `STATEMENTDATE`) with browser `localStorage` persistence and **Reset** back to DB defaults, full multi-field **Filter…** modal & live search, primary/secondary `▲`/`▼` sort indicator, drag-to-resize columns saved in `localStorage`, MMEX row coloring (`USER_COLOR1..7`, `#F0F5EB`/`#E0E7F0` alternating stripes, `#7486A8` future-date tint, native OS `Highlight` selection, unreconciled bolding, empty white bullet for unreconciled rows, and status icons), and a read-only MMEX-style vertical **Transaction Details** modal (double-click or **View** button) with **Cancel**. **Stock Portfolios** (`StockPanel`) and **Assets** (`AssetPanel`) mirror MMEX's dedicated holdings/asset grids (`LIST_STOCKS`, `LIST_ASSETS`), `PROFIT.svg`/`LOSS.svg` status icons, `All` / `Non-Zero` and Asset Type filters, live search, header totals/gain-loss summaries, and read-only detail modals with linked **Trade History** / **Asset Transactions**.
- **Database File Browser & Upload (`MMB_UPLOAD_ENABLE`):** Browse `.mmb`/`.emb` files in your `MMB_PATH` folder from the login/logout screen, switch between databases with **Select**, upload new/replacement files (with overwrite confirmation), or delete files—controlled via `MMB_UPLOAD_ENABLE=true` (default) and `MMB_MAX_UPLOAD_MB=100`. Set `MMB_UPLOAD_ENABLE=false` for strict read-only sync deployments (selecting existing files still works).
- **Exact MMEX v1.9.5 Reports Tree, Styling & Charts:** Mirrors MMEX's desktop **Reports** (`PIE_CHART.svg`) and **General Report Manager** (`NAV_GRM.svg`) trees using official `master.css` (`.shadowTitle`, `.shadowGraph`, `.report-table`), `apexcharts.min.js` (with MMEX theme colors, proportional `70%`/`95%` chart widths with `auto` height, and scrollable right-hand `% + value` pie legends), collapsible category rows (**Collapse All / Expand All**, collapsed by default with `#428bca` hyperlink styling and single-item root grouping), nested drill-down hyperlinks to **Transaction Details** (`<< Back`, ascending date/ID sort respecting `TRANSACTION_USE_DATE_TIME`, Void `STATUS='V'` rows shown as `0.00`, `Color` marker column via `USER_COLOR1..7`, currency-prefixed amounts, `sorttable_customkey` header sorting, Account/Payee/Category/ID detail cards), 12-month pivot grids & `<< < > >>` month shifter for **Categories → Monthly**, chart-only `LINE_DATETIME` **Forecast**, `USAGE_V1` **My Usage** (`mmexini.db3`), historical **Summary of Accounts** balance grids (`Account Types` / `Accounts` view, `today` end-date clamping, `INITIALDATE`, Investment stocks & `ASSETS_V1`, zero-column hiding), full `BILLSDEPOSITS_V1` forward Cash Flow projections (`REPEATS` `0`–`16`), `SPLITTRANSACTIONS_V1` split expansion, `Parent:Child` category paths, `CURRENCYHISTORY_V1` nearest-date conversion, collapsible left report sidebar on all devices (via **☰ Menu**), and non-wrapping report columns with horizontal table scrolling. Supports both `.mmb` and `.emb` encrypted database files.
- **Custom Reports (`REPORT_V1`):** Runs your active (`ACTIVE = 1`) database SQL + sandboxed Lua (`record:get`/`set`, `result:set`) + `htmltmpl` templates. Mirrors desktop MMEX by silently swallowing Lua `handle_record`/`complete` runtime errors by default; set `REPORT_SHOW_LUA_ERRORS=true` to display Lua compile & runtime errors in a red alert box at the top of the report for debugging.
- **Static Print / PNG Snapshot View:** Every built-in and custom report includes a compact printer icon button to the right of the date/FY badge that opens a 100% static new-tab version (without the sidebar, app header, or criteria toolbar). All ApexCharts, Google Charts SVG, and `ChartNew.js` `<canvas>` graphs are converted to exact `1×` PNG images, collapsed/sorted table states are frozen, scripts and drill-down links are stripped, and a non-printing **Print** / **Save HTML** bar lets you print or download a standalone, script-free HTML file with embedded PNG charts.
- **MMEX Database Settings, Desktop `mmexini.db3` & Date Selector:** Automatically reads `INFOTABLE_V1`, `CURRENCYFORMATS_V1`, and `SETTING_V1` settings from your `.mmb`/`.emb`—including `DATEFORMAT`, `USERNAME`, `BASECURRENCYID`, `FINANCIAL_YEAR_START_DAY`/`MONTH`, `REPORTING_FIRSTDAY`, `REPORTING_FIRST_WEEKDAY`, `HIDDEN_REPORTS`, and per-report saved filters/settings (`REPORT_FILTER_DEDICATED_<id>`, `REPORT_FILTER_ALL`, `REPORT_<id>`). Because desktop MMEX stores customized **Period** ranges (`REPORTING_RANGE`) and report zoom (`HTMLSCALE`) in its separate `mmexini.db3` settings file, you can also place or upload `mmexini.db3` alongside your `.mmb`/`.emb` (or set `MMEX_INI_PATH`) to mirror your exact desktop Period menu. Web-side filter adjustments are remembered per report in browser `localStorage` with a **Reset** button, keeping your database files 100% untouched.

### Supported MMEX Account Types
The read-only **Account, Portfolio & Asset Viewers** support all **8 of 8** built-in MMEX Desktop account types:
- **Account Transactions Viewer (`JournalPanel`):** **Bank Accounts** (`Checking`), **Credit Card Accounts** (`Credit Card`), **Cash Accounts** (`Cash`), **Loan Accounts** (`Loan`), **Term Accounts** (`Term`), **Share Accounts** (`Shares`), **Stock Portfolio Cash Ledgers**, and **Asset** ledger accounts.
- **Dedicated Read-Only Panels:** **Stock Portfolios** (`Investment` / `STOCK_V1`, `StockPanel`) and **Assets** (`ASSETS_V1`, `AssetPanel`).

---

## Option 1: Docker Compose (Recommended for Self-Hosting & Synced Databases)

This is the easiest way to run MMEX Web Viewer on a home server, NAS, or VPS while keeping your `.mmb` file synced from your desktop or mobile MMEX app.

### 1. Sync your `.mmb` database to a host folder
Because MMEX Web Viewer mounts your folder **read-only (`:ro`)** and reads a temporary copy in RAM per request, it will **never lock or conflict** with your sync tool.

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
      - MMB_UPLOAD_ENABLE=true
      # Optional: explicit path to desktop mmexini.db3 (auto-detected if placed in /data/mmexini.db3)
      # - MMEX_INI_PATH=/data/mmexini.db3
      # - MMB_MAX_UPLOAD_MB=100
      # Set to true if serving behind an HTTPS reverse proxy (Caddy, Nginx, Traefik)
      # - SECURE_COOKIES=false
      # - SESSION_TTL_HOURS=12
      # - REPORT_SHOW_LUA_ERRORS=false
    volumes:
      # Writable for UI upload/delete; append :ro and set MMB_UPLOAD_ENABLE=false for strict read-only sync
      - /srv/mmex-data:/data
    tmpfs:
      - /dev/shm:size=64m
```

### 3. Start & Open in Browser
```bash
docker compose up -d --build
```
Open `http://<your-server-ip>:8085` on your computer, iPad, or phone and unlock with your `.mmb` database password.

> **Security Tip:** On a trusted LAN or Tailscale/WireGuard VPN, plain HTTP works out of the box. If exposing to the public internet, put it behind an HTTPS reverse proxy and set `SECURE_COOKIES=true`.

> [!CAUTION]
> **Unencrypted Databases (`SQLite format 3`):** MMEX Web Viewer also supports unencrypted `.mmb` / `.emb` files (detecting the plain SQLite3 header and opening them without a password). In **single-user mode** (`OIDC_ENABLED=false`), an unencrypted database has **no password gate** — anyone who can reach the web UI can open and view your financial data. For any network-exposed deployment, always encrypt your database with a strong SQLCipher password in MMEX Desktop, enable **Option 4 (Multi-User OIDC)**, or place the app behind reverse-proxy authentication.

> **Tip — Syncing Your Custom Desktop Period Menu (`mmexini.db3`):** Desktop MMEX saves custom Period ranges (`REPORTING_RANGE`) and `HTMLSCALE` in `mmexini.db3`, which you can copy/sync into `/data/mmexini.db3` or upload in **Browse Databases**:
> - **Windows:** `%APPDATA%\MoneyManagerEx\mmexini.db3`
> - **macOS:** `~/Library/Application Support/MoneyManagerEx/mmexini.db3`
> - **Linux:** `~/.mmex/mmexini.db3`

---

## Option 2: Local Installation (Python `.venv`)

### 1. Install Dependencies
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
```

### 2. Try It with the Sample Database (Optional)
Generate a sample encrypted `database.mmb` (password: `demo1234`) with 12 months of transactions, splits, tags, custom fields, and custom `REPORT_V1` reports:
```bash
./script/reset_sample_db.sh
```

### 3. Start the Server
```bash
# Uses ./database.mmb by default, or pass your own .mmb / .emb path:
./script/start.sh /path/to/your_database.emb
```
- Open `http://localhost:8000` (or `http://<this-machine-ip>:8000` from another device on your network).
- Press `Ctrl+C` in the terminal anytime to stop the server cleanly.

---

## Option 3: Auto-Sync via Built-In WebDAV (`FreeFileSync` + `RealTimeSync`)

MMEX Web Viewer includes an optional, hardened **WebDAV** endpoint (`WsgiDAV`) disabled by default. When enabled, desktop clients on **macOS, Windows, and Linux** can push `.mmb` / `.emb` and `mmexini.db3` updates automatically whenever MMEX saves changes.

### 1. Enable WebDAV on the Server
In `docker-compose.yml` (or your environment), set `WEBDAV_ENABLE=true`, provide credentials (`WEBDAV_USER` + `WEBDAV_PASSWORD` or `WEBDAV_PASSWORD_FILE` for Docker secrets), and ensure `/data` is writable (no `:ro`):
```yaml
environment:
  - MMB_PATH=/data/my_finances.mmb
  - WEBDAV_ENABLE=true
  - WEBDAV_PATH=/webdav
  - WEBDAV_USER=mmexsync
  - WEBDAV_PASSWORD=change-me-strong-password
  # Or use a secret file instead of WEBDAV_PASSWORD:
  # - WEBDAV_PASSWORD_FILE=/run/secrets/webdav_password
  # Brute-force protection (per client IP):
  - WEBDAV_MAX_FAILED_ATTEMPTS=5
  - WEBDAV_LOCKOUT_SECONDS=60
volumes:
  - /srv/mmex-data:/data
```

**Security Protections Built In:**
- **Fail-Closed:** Refuses to serve WebDAV (`503`) if `WEBDAV_ENABLE=true` without `WEBDAV_USER` and a password.
- **HTTP Digest + Basic Auth:** FreeFileSync negotiates Digest Auth automatically (preventing plaintext credentials over LAN HTTP); behind HTTPS (Caddy/Nginx/Traefik) or Tailscale/WireGuard, traffic is also encrypted in transit.
- **Strict Filename Allowlist:** Only `.mmb`, `.emb`, `mmexini.db3`, and FreeFileSync atomic/lock files (`*.ffs_tmp`, `*.ffs_lock`, `sync.ffs_db`) in the root `/data` folder are accepted (`403` for anything else or subdirectories).
- **Brute-Force Rate Limiting:** Repeated failed auth attempts per IP trigger `429 Too Many Requests`.

### 2. Configure FreeFileSync + RealTimeSync (macOS / Windows / Linux)
1. Open **FreeFileSync**:
   - **Left folder:** Your local MMEX database folder (e.g. `~/Documents/MMEX`).
   - **Right folder:** Click the cloud icon → **WebDAV** → enter `https://<your-host>/webdav` (or `http://<lan-ip>:8085/webdav`), username (`WEBDAV_USER`), and password (`WEBDAV_PASSWORD`).
   - **Include Filter (`F7`):** `*.mmb`, `*.emb`, `mmexini.db3`
   - **Synchronization (`F8`):** Choose **Update** (push local changes to server without deleting server backups) or **Mirror**.
2. Save as a batch job: **File → Save as a batch job…** (e.g. `MMEX_Sync.ffs_batch`, enable **Run minimized** and **Ignore errors** if desired for background use).
3. Open **RealTimeSync** (bundled with FreeFileSync):
   - Drag/open `MMEX_Sync.ffs_batch` into RealTimeSync, verify the monitored local folder, set **Idle time** to `5`–`10` seconds (so MMEX finishes writing), and click **Start**.
4. **Auto-start at login:**
   - **macOS:** Save the `.ffs_real` config and add a Login Item or `launchd` LaunchAgent (`~/Library/LaunchAgents/com.mmex.realtimesync.plist`) running `/Applications/FreeFileSync.app/Contents/MacOS/RealTimeSync ~/Documents/MMEX_Sync.ffs_real`.
   - **Windows:** Add a shortcut to `RealTimeSync.exe "C:\path\MMEX_Sync.ffs_real"` in `shell:startup` or Task Scheduler.
   - **Linux:** Create a `systemd --user` service running `RealTimeSync ~/MMEX_Sync.ffs_real`.

### 3. Alternative: Rclone / Rclone UI (macOS, Windows, Linux)
Because `.mmb` SQLCipher databases often keep the exact same byte size across edits, **do not** use `--ignore-times` (which forces a full upload every run). Use one of these two options instead:
- **Option A — Preserve exact timestamps (`owncloud` / `nextcloud` vendor, Recommended):**
  In your Rclone / Rclone UI WebDAV remote settings, set **Vendor** to **`owncloud`** (or **`nextcloud`**). Rclone will send the `X-OC-Mtime` header on upload, which MMEX Web Viewer applies to the saved file so plain `rclone copy` / `rclone sync` uploads only when the file actually changed—even if its byte size stayed identical.
- **Option B — Generic WebDAV (`other` vendor):**
  If you keep **Vendor** as **`other`**, pass **`--update` (`-u`)** and **`--use-server-modtime`** (without `--ignore-times`), so rclone compares your local modification time against the server's last upload timestamp and skips unchanged files.

---

## Option 4: Multi-User OIDC Mode (Admin + Per-User Folders + Chrooted WebDAV)

Set `OIDC_ENABLED=true` to enable multi-user mode (when `false`, MMEX Web Viewer runs in classic single-user mode):
- **Local Admin (`ADMIN_USERNAME` / `ADMIN_PASSWORD` or First-Run Setup):** Manages pre-approved OIDC users (no auto-provisioning) and cannot access any financial databases or reports.
- **Emergency Admin Recovery (`ADMIN_RESET_PASSWORD`):** Set `ADMIN_RESET_PASSWORD` (min 8 chars) and restart the container to reset the Admin password and revoke old Admin sessions, then remove it from your environment.
- **Per-User Isolation:** Each OIDC user gets `/data/users/<slug>/` for their own `.mmb`/`.emb` and `mmexini.db3` files.
- **Per-User Chrooted WebDAV:** When `WEBDAV_ENABLE=true` in OIDC mode, `WEBDAV_USER`, `WEBDAV_PASSWORD`, and `WEBDAV_PASSWORD_FILE` are **not needed** (ignored). Instead, each user (or Admin) generates a **WebDAV App Password** (`WebDAV Sync` in the header), and connecting FreeFileSync or Rclone to `/webdav/` with their OIDC username + App Password automatically chroots `/` to `/data/users/<slug>/`.

---

## Environment Variables Reference

### Core & Database
| Variable | Default | Description |
|---|---|---|
| `MMB_PATH` | `/data/database.mmb` | Path to the default `.mmb` or `.emb` database file (its parent folder is browsable in single-user mode). |
| `MMEX_INI_PATH` | *(auto-detect)* | Optional explicit path to desktop `mmexini.db3`. When unset, checks `mmexini.db3` in the active database folder. |
| `MMB_UPLOAD_ENABLE` | `true` | Allow uploading/deleting `.mmb`, `.emb`, and `mmexini.db3` files in the UI (`false` for strict read-only sync). |
| `MMB_MAX_UPLOAD_MB` | `100` | Maximum upload size in MiB for database/settings uploads. |
| `DATA_DIR` | *(parent of `MMB_PATH`)* | Root data directory for multi-user `.mmex-auth/users.db` and `/users/<slug>/` folders. |
| `NATIVE_MANIFEST_PATH` | `app/native_reports_manifest.json` | Optional override path for the MMEX native reports & date-range manifest JSON. |

### Security, Sessions & Reports
| Variable | Default | Description |
|---|---|---|
| `SECURE_COOKIES` | `false` | Set `true` behind an HTTPS reverse proxy to mark session cookies `Secure`. |
| `SESSION_TTL_HOURS` | `12` | In-memory database unlock & OIDC auth session lifetime in hours. |
| `SETTINGS_EDIT_ENABLE` | `true` | Allow writing settings back to `.mmb` (`INFOTABLE_V1`) and `mmexini.db3` (`SETTING_V1`) via the Options modal (`false` or `:ro` mount forces read-only view). |
| `REPORT_SHOW_LUA_ERRORS` | `false` | When `false`, mirrors MMEX Desktop by swallowing `handle_record`/`complete` Lua runtime errors; set `true` to show a top red alert box for debugging. |
| `REPORT_TABLE_NOWRAP` | `false` | When `false`, custom GRM table cells wrap like MMEX Desktop `master.css`; set `true` to force `white-space: nowrap` on custom report table cells. |

### WebDAV Sync
| Variable | Default | Description |
|---|---|---|
| `WEBDAV_ENABLE` | `false` | Enable the hardened `WsgiDAV` push-sync endpoint (fail-closed if credentials are missing in single-user mode). |
| `WEBDAV_PATH` | `/webdav` | Mount path for the WebDAV endpoint. |
| `WEBDAV_USER` | *(empty)* | Single-user WebDAV username (ignored when `OIDC_ENABLED=true`). |
| `WEBDAV_PASSWORD` | *(empty)* | Single-user WebDAV password (ignored when `OIDC_ENABLED=true`). |
| `WEBDAV_PASSWORD_FILE` | *(empty)* | Optional file path (e.g. Docker secret) containing `WEBDAV_PASSWORD`. |
| `WEBDAV_MAX_FAILED_ATTEMPTS` | `5` | Failed auth attempts per client IP before rate-limiting (`429`). |
| `WEBDAV_LOCKOUT_SECONDS` | `60` | Lockout duration in seconds after exceeding `WEBDAV_MAX_FAILED_ATTEMPTS`. |

### Multi-User OIDC & Admin
| Variable | Default | Description |
|---|---|---|
| `OIDC_ENABLED` | `false` | Enable multi-user OIDC SSO, Admin user management, and per-user chrooted folders/WebDAV. |
| `OIDC_ISSUER_URL` | *(empty)* | OIDC provider issuer URL (used for `.well-known/openid-configuration` discovery). |
| `OIDC_CLIENT_ID` | *(empty)* | OIDC client ID. |
| `OIDC_CLIENT_SECRET` | *(empty)* | OIDC client secret (optional for public PKCE clients). |
| `OIDC_REDIRECT_URI` | *(empty)* | Full callback URL (`https://<your-host>/api/auth/oidc/callback`). |
| `OIDC_DISPLAY_NAME` | `SSO / OIDC` | Button label on the SSO sign-in card. |
| `OIDC_SCOPES` | `openid profile email` | Space-separated OIDC scopes requested during login. |
| `OIDC_USERNAME_CLAIM` | `preferred_username` | ID token / userinfo claim mapped to pre-approved OIDC usernames. |
| `OIDC_CA_CERT` | *(empty)* | Optional custom CA certificate bundle path for self-signed/internal OIDC issuers. |
| `OIDC_TLS_SKIP_VERIFY` | `false` | Skip TLS verification for OIDC discovery/token/JWKS calls (dev/testing only). |
| `ADMIN_USERNAME` | `admin` | Local Admin username for bootstrap & first-run setup. |
| `ADMIN_PASSWORD` | *(empty)* | Optional non-interactive Admin bootstrap password (min 8 chars). |
| `ADMIN_RESET_PASSWORD` | *(empty)* | Emergency Admin password reset on startup (revokes old Admin sessions; remove after use). |

---

## Aligning Native Reports & Assets with Future MMEX Releases
When a new version of Money Manager Ex is released, refresh both the native report tree/parameters (`src/app/mmFrame.cpp` & `src/report/_ReportBase.cpp`) and official CSS/JS/icon assets with:
```bash
./script/sync_mmex_native_reports.sh               # pulls latest MMEX release
./script/sync_mmex_assets.sh                       # pulls official master.css, apexcharts, icons
# Or pin a specific MMEX release tag:
./script/sync_mmex_native_reports.sh --tag v1.9.5
./script/sync_mmex_assets.sh --tag v1.9.5
```

---

## Development & Testing
```bash
# Run syntax/shell checks + all pytest tests with per-test output
./script/test.sh

# Optionally pass pytest flags (e.g. filter by test name)
./script/test.sh -k test_auth

# Regenerate the 11 PNG screenshots in docs/screenshots/ (uses headless Chrome + Playwright)
./script/capture_screenshots.sh
```

### Comparative Testing with MMEX Desktop (Docker + Xvfb)
To run the real **MMEX Desktop** binary (`v1.9.5` by default) in an isolated Ubuntu 24.04 + Xvfb container against a temporary copy of `database.mmb` and `mmexini.db3` (without ever modifying your repo files):
```bash
# 1. Build the isolated MMEX Desktop container image
./script/mmex_desktop.sh build

# 2. Headless capture: unlocks a temp copy of database.mmb and saves PNGs to docs/desktop_compare/
./script/mmex_desktop.sh capture

# 3. Full side-by-side comparison suite (MMEX Desktop + Web UI + docs/desktop_compare/index.html)
./script/mmex_desktop.sh compare

# 4. Interactive browser VNC (noVNC on http://localhost:6080/vnc.html) to click through MMEX Desktop
./script/mmex_desktop.sh vnc

# 5. Clean up container & temporary captures (add --all to also remove the Docker image)
./script/mmex_desktop.sh clean
```
Optional flags: `--tag <ver>`, `--db <path>`, `--ini <path>`, `--password <pw>`, `--out <dir>`, `--port <port>` (`./script/mmex_desktop.sh help`).
