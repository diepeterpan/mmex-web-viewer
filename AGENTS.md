# AGENTS.md — MMEX Web Viewer

## Overview & Versioning
Read-only, self-hosted web viewer for encrypted Money Manager Ex (`.mmb`) SQLCipher databases. Serves synced official MMEX Standard Reports (`moneymanagerex/general-reports`) and in-database custom reports (`REPORT_V1`).

- **Version (`VERSION`):** SemVer (`0.1.31` at project root, exposed by `app/main.py`).
- **Version Bump Rule:** Increment the patch version in `VERSION` (e.g. `0.1.0` -> `0.1.1`) on every code change after all tests pass.

## Tech Stack
- **Backend:** Python 3.12+ (local `.venv` on 3.13.5), FastAPI (`0.115.6`), Uvicorn (`0.34.0`), Jinja2 (`3.1.5`), `python-multipart` (`0.0.20`), `WsgiDAV` (`4.3.3`), `a2wsgi` (`1.10.8`), `httpx` (`>=0.28.0`), `PyJWT[crypto]` (`>=2.10.0`), `argon2-cffi` (`>=23.1.0`).
- **Database & Reports:** `sqlcipher3-binary` (`0.5.4`), `lupa` (`>=2.4`, Lua 5.4), built-in pure-Python `htmltmpl` renderer in `app/report_engine.py`.
- **Testing:** `pytest` + `httpx` (`requirements-dev.txt`).

## Folder Layout
- `app/`
  - `main.py` — FastAPI routes (`/api/status`, `/api/databases`, `/api/databases/select`, `DELETE /api/databases/{filename}`, `/api/upload`, `/api/settings-db/upload`, `DELETE /api/settings-db`, `/api/login`, `/api/logout`, `/api/settings`, `/api/accounts`, `/api/bank-accounts`, `/api/accounts/{target}/transactions`, `/api/transactions/{id}`, `/api/scheduled-transactions`, `/api/scheduled-transactions/{id}`, `/api/date-ranges`, `/api/reports`, `/api/reports/native/transaction-details`, `/api/reports/native/{id}`, `/api/reports/custom/{id}`), in-memory `SESSIONS`.
  - `account_viewer.py` — read-only **Account Transactions Viewer** for **Bank**, **Credit Card**, **Cash**, and **Term** accounts (`get_bank_accounts_payload()`, `get_account_transactions()`, `get_transaction_detail()`) plus read-only **Scheduled Transactions Viewer** (`get_scheduled_transactions()`, `get_scheduled_transaction_detail()`), honoring `NAVIGATOR_SETTINGS`, MMEX `JournalPanel`/`JournalList` (`LIST_TRANS1/2/3`) & `SchedPanel`/`SchedList` (`LIST_SCHEDULED`), Credit Card available credit & usage bar, running balance, filters, primary/secondary sorting, and `USER_COLOR1..7` row coloring.
  - `html_builder.py` — shared MMEX `mmHTMLBuilder`-compatible renderer (`.shadowTitle` with `From … till …` / `start_day`, `.shadowGraph` ApexCharts via `build_mmex_chart()` with MMEX palette & legends, `.shadow` `.report-table`, DB `GROUP_SEPARATOR`/`DECIMAL_POINT` formatting, non-wrapping columns with horizontal pane scroll).
  - `native_reports.py` & `native_reports_manifest.json` — MMEX v1.9.5 native **Reports** tree renderer (12-month **Categories → Monthly** pivot + `BARLINE`, hierarchical **Categories** + `PIE`, **Income vs. Expenses** `BAR`/`BARLINE`, **Payees** `PIE` with all slices, chart-only `LINE_DATETIME` **Forecast**, `USAGE_V1` **My Usage** `PIE`, **Summary of Accounts** `STACKEDBARLINE` pivot, full `BILLSDEPOSITS_V1` `REPEATS` `0`–`16` Cash Flow projections, `SPLITTRANSACTIONS_V1`/`BUDGETSPLITTRANSACTIONS_V1` expansion, `CURRENCYHISTORY_V1` nearest-date conversion, `Parent:Child` categories) + source-extracted tree & `PARAM_MASK` manifest.
  - `settings.py` — reads `INFOTABLE_V1`, `CURRENCYFORMATS_V1`, and `SETTING_V1` (`DATEFORMAT`, `USERNAME`, `BASECURRENCYID`, `FINANCIAL_YEAR_START_*`, `REPORTING_FIRSTDAY`, `REPORTING_FIRST_WEEKDAY`, `HIDDEN_REPORTS`, `HTMLSCALE` from optional `mmexini.db3` or DB).
  - `db.py` — `open_mmb_readonly()` and `open_mmex_ini_readonly()` copy `.mmb`/`.emb` or optional `mmexini.db3` (`MMEX_INI_PATH` or next to `.mmb`/`.emb`) to `/dev/shm` (or tempdir) with `PRAGMA query_only = ON;`, and delete the temp copy on exit; also manages `MMB_PATH` folder listing/selection/sanitization.
  - `date_ranges.py` — MMEX `mmDateRange2` evaluator (`"<label>; <name>"` / `so..eo p` / `F` / `,`) + `REPORTING_RANGE_DEFAULT` (28 presets); loads `REPORTING_RANGE` from `mmexini.db3` (`SETTING_V1`) first, then DB `SETTING_V1`/`INFOTABLE_V1`, then defaults.
  - `report_engine.py` — sandboxed Lua (`record:get`/`set`, `result:set`, safe `os.date`) + `htmltmpl` parser (`TMPL_VAR`, `TMPL_LOOP`, `TMPL_IF`, `TMPL_UNLESS`, `<!-- TMPL_* -->`) + `&begin_date`/`&end_date`/`&single_date`/`&only_years` substitution.
  - `auth_store.py` — multi-user SQLite store (`<DATA_DIR>/.mmex-auth/users.db`) for local Admin (`ADMIN_USERNAME`/`ADMIN_PASSWORD`/`ADMIN_RESET_PASSWORD`), pre-approved OIDC users, `auth_sessions`, Argon2id + Digest HA1 WebDAV App Passwords, and isolated `/data/users/<slug>/` folders.
  - `oidc.py` — OIDC SSO client (`OIDCConfig`, `OIDCService`) with discovery, JWKS signature verification, PKCE `S256`, `state`/`nonce`, `userinfo` fallback, and custom CA support.
  - `webdav.py` — optional, fail-closed `WsgiDAV` + `a2wsgi` sync endpoint (`WEBDAV_ENABLE=true`, mounted at `WEBDAV_PATH` `/webdav`) with HTTP Basic + Digest auth, `X-OC-Mtime` preservation, per-IP brute-force rate limiting (`WebDAVGuardASGI`), strict MMEX + FreeFileSync filename allowlist, and per-user chrooted `MultiUserWebDAVDomainController` + `PerUserFilesystemProvider` when `OIDC_ENABLED=true`.
  - `templates/index.html` — mobile/iPad-responsive UI with login form, global date selector toolbar, and searchable grouped sidebar.
- `script/`
  - `start.sh` — starts Uvicorn on `0.0.0.0:8000` (accepts optional `.mmb`/`.emb` path arg).
  - `test.sh` — runs `compileall`, `bash -n script/*.sh`, and `pytest -v -rA -s --tb=short` with per-test output.
  - `create_sample_db.py` & `reset_sample_db.sh` — generates/resets encrypted `database.mmb` (`demo1234`, SQLCipher v4) with 12 months of dummy transactions, splits, tags, custom fields, `USER_COLOR1..7`, and scheduled items.
  - `capture_screenshots.py` & `capture_screenshots.sh` — launches Uvicorn against a fresh sample DB and captures 8 UI screenshots into `docs/screenshots/` using Playwright + headless Chrome.
  - `sync_mmex_native_reports.py` & `sync_mmex_native_reports.sh` — interrogates `moneymanagerex/moneymanagerex` (`src/app/mmFrame.cpp` & `src/report/_ReportBase.cpp`) to update `app/native_reports_manifest.json`.
  - `sync_mmex_assets.py` & `sync_mmex_assets.sh` — syncs official `master.css`, `apexcharts.min.js`, `jquery.min.js`, `sorttable.js`, `ChartNew.js`, logos, and icons from `moneymanagerex/moneymanagerex` + submodules into `app/static/`.
  - `mmex_desktop.sh` (+ `docker/Dockerfile.mmex-desktop`, `docker/mmex_desktop_entrypoint.sh`, `docker/mmex_compare_desktop.sh`, `script/capture_compare.py`) — manages an isolated Ubuntu 24.04 + Xvfb + noVNC MMEX Desktop container (`build`, `capture`, `compare`, `vnc`, `clean`, `help`) for comparative testing against a temporary copy of `.mmb` + `mmexini.db3`.
- `tests/` — `pytest` suite (`tests/test_app.py`).

## Build, Lint & Test Commands
```bash
# 1. Setup venv (app + dev test deps)
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt

# 2. Run locally
./script/start.sh

# 3. Run syntax/shell checks + pytest suite (required after every change)
./script/test.sh

# 4. Regenerate sample database.mmb
./script/reset_sample_db.sh

# 5. Refresh native MMEX Reports tree & params from moneymanagerex/moneymanagerex
./script/sync_mmex_native_reports.sh

# 6. Refresh official MMEX CSS, JS libraries, logos & icons from GitHub
./script/sync_mmex_assets.sh

# 7. Refresh docs/screenshots/ PNGs after UI changes
./script/capture_screenshots.sh
```

## Coding Conventions
- **No Auto-Commit:** Never run `git commit` or `git push` automatically after making changes; committing and pushing are always manual actions unless the user explicitly asks for them.
- **Use MMEX GitHub Helper Scripts:** Always attempt to use or create helper `.sh` and `.py` scripts in `script/` (`sync_mmex_native_reports.*`, `sync_mmex_assets.*`, `create_sample_db.py`/`reset_sample_db.sh`, `test.sh`, `start.sh`) to extract, copy, and align code/assets directly from `moneymanagerex/moneymanagerex` on GitHub, and document any new helpers here.
- **Tests Required:** Always write `pytest` tests in `tests/` covering all new code and code paths (success, error, fallback, and edge cases) for every feature or bugfix, and run `./script/test.sh` before finishing.
- **Keep `README.md` & Screenshots Current:** Update `README.md` with user-friendly installation, usage, and configuration details on every feature or behavior change, and refresh `docs/screenshots/` via `./script/capture_screenshots.sh` whenever the UI changes.
- **Sample DB Rule:** Never edit `database.mmb` manually. All sample DB schema, data, custom range, and `REPORT_V1` changes must be made in `script/create_sample_db.py` so `./script/reset_sample_db.sh` reproduces 100% of it.
- **Read-Only & Sandbox:** Always open `.mmb` files via `open_mmb_readonly()`. Never enable `os.execute`, `io`, `package`, `require`, `dofile`, or `loadfile` in `app/report_engine.py`.
- **HTML Escaping:** Escape DB/user strings in rendered HTML (`html.escape` or `ESCAPE="HTML"`).

## Config & Environment Gotchas
- **`docker-compose.yml`:** Contains placeholder paths (`MMB_PATH=/data/your_database.mmb` and `/path/to/your/mmex/folder:/data:ro`) that must be customized before `docker compose up`.
- **`Dockerfile`:** Uses `python:3.12-slim` and copies `standard_reports/` and `VERSION` into `/srv`. On Python 3.13+, `lupa>=2.4` is required for prebuilt wheels, and `htmltmpl==1.22` is not on PyPI (handled internally by `app/report_engine.py`).
- **Single-Worker Only:** `SESSIONS` in `app/main.py` is an in-memory dictionary; running Uvicorn with `--workers > 1` will break session cookies.
- **Cookies over HTTP vs. HTTPS:** `SECURE_COOKIES` defaults to `false` for local/LAN HTTP; set `SECURE_COOKIES=true` when behind an HTTPS reverse proxy.
- **Custom Report Lua Errors (`REPORT_SHOW_LUA_ERRORS`):** Defaults to `false` to mirror desktop MMEX (`LuaGlue::invokeVoidFunction` swallows `handle_record`/`complete` runtime errors, only `doString` compile errors go to `TMPL_LOOP ERRORS`). Set `REPORT_SHOW_LUA_ERRORS=true` to surface all Lua errors in a red top alert box and suppress duplicate bottom `TMPL_LOOP ERRORS`.
- **MMEX Desktop Asset Refs:** Official `.htt` templates in `standard_reports/` reference `memory:ChartNew.js`, `memory:sorttable.js`, and `memory:master.css`; browsers safely ignore these desktop wxWebView virtual URLs.
