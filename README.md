# MMEX Web Reports

Read-only, self-hosted web viewer for encrypted **Money Manager Ex (`.mmb`)** SQLCipher databases. Serves synced official MMEX Standard Reports (`moneymanagerex/general-reports`) and in-database custom reports (`REPORT_V1`) with MMEX-compatible date range filtering.

## Features
- **Zero-Write Security:** Unlocks `.mmb` databases (SQLCipher v4/v3 auto-detect) in `/dev/shm` (or tempdir) with `PRAGMA query_only = ON;` and deletes the temporary copy after each request.
- **Official MMEX Standard Reports:** Synced from `moneymanagerex/general-reports` (`standard_reports/`) with local `ChartNew.js`, `sorttable.js`, and `master.css`.
- **Custom Reports (`REPORT_V1`):** Sandboxed Lua (`lupa`) + pure-Python `htmltmpl` renderer (`record:get`/`set`, `result:set`, `TMPL_VAR`, `TMPL_LOOP`, `TMPL_IF`, `TMPL_UNLESS`).
- **MMEX Date Selector:** Supports MMEX's 28 `REPORTING_RANGE_DEFAULT` presets, `INFOTABLE_V1` financial year settings, and DB-stored `REPORTING_RANGE` custom ranges.

## Quickstart (Local)
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt

# Optional: generate a sample encrypted database.mmb (password: demo1234)
./script/reset_sample_db.sh

# Start the web server (default: http://0.0.0.0:8000)
./script/start.sh /path/to/your_database.mmb
```

## Refreshing Official MMEX Standard Reports
```bash
./script/sync_mmex_reports.sh              # latest GitHub release
./script/sync_mmex_reports.sh --tag v2.0.3 # specific release tag
```

## Docker
Update `MMB_PATH` and the volume mount in `docker-compose.yml`, then run:
```bash
docker compose up -d --build
```
Set `SECURE_COOKIES=true` when serving behind an HTTPS reverse proxy.

## Testing & Syntax Checks
```bash
.venv/bin/python -m compileall -q app script tests && bash -n script/*.sh
.venv/bin/pytest -v
```
