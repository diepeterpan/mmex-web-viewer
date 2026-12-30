================================================================================
MMEX Web Viewer — Standalone Portable Package for macOS (Apple Silicon / ARM64)
================================================================================

This is a completely self-contained, read-only web viewer for Money Manager Ex
(.mmb / .emb) databases on Apple Silicon Macs (M1/M2/M3/M4+, macOS ARM64).

- No Homebrew, Xcode, or Python installation required.
- Does not modify or touch any locally installed software or Python packages.
- Works 100% offline once unzipped.
- Deleting this folder removes everything cleanly.

--------------------------------------------------------------------------------
1. EXTRACT
--------------------------------------------------------------------------------
Double-click the .zip file in Finder (or unzip in Terminal) to extract the
folder, for example into ~/Applications/mmex-web-viewer-macos-arm64 or
~/Downloads/mmex-web-viewer-macos-arm64.

--------------------------------------------------------------------------------
2. ONE-TIME MACOS GATEKEEPER STEP (IMPORTANT)
--------------------------------------------------------------------------------
When a .zip file is downloaded via Safari, Chrome, Mail, or AirDrop, macOS
attaches a quarantine flag to the bundled Python runtime and native libraries.

Easiest (BEFORE extracting — no -r flag needed):
  Open Terminal and clear quarantine on the downloaded .zip file first, then
  unzip it normally:

    /usr/bin/xattr -d com.apple.quarantine ~/Downloads/mmex-web-viewer-*-macos-arm64.zip

OR, if you already extracted the folder:
  Run ONCE on the extracted folder (adjust the path if you moved it elsewhere):

    /usr/bin/xattr -dr com.apple.quarantine ~/Downloads/mmex-web-viewer-*-macos-arm64

(Or cd into the extracted folder and run: /usr/bin/xattr -dr com.apple.quarantine .)
(Note: Calling /usr/bin/xattr explicitly avoids third-party xattr tools from
Homebrew/Python/Conda in PATH that may not support the -r recursive flag.)
(Tip: You can also type "/usr/bin/xattr -dr com.apple.quarantine " with a trailing
space, drag the extracted folder from Finder into Terminal, and press Enter.)

--------------------------------------------------------------------------------
3. RUN
--------------------------------------------------------------------------------
Option A — Double-click in Finder (easiest):
  1. Copy your .mmb or .emb database file (and optional mmexini.db3) into the
     "data" folder inside this directory — OR upload/browse it from the web UI
     after launch.
  2. Double-click "Start MMEX Web Viewer.command".
  3. Terminal opens, starts the local server on http://127.0.0.1:8000, and
     automatically opens your default web browser.

Option B — Launch from Terminal with an existing MMEX database path:
  Open Terminal in this folder and pass the path to your database file:

    ./start-macos.sh "/Users/yourname/Documents/MMEX/my_finances.mmb"

  Optional environment variables:
    PORT=8085 ./start-macos.sh             # Use a different port (default 8000)
    HOST=0.0.0.0 ./start-macos.sh          # Allow LAN devices (iPad/iPhone)
    MMEX_INI_PATH=/path/to/mmexini.db3 ./start-macos.sh

  Note: Your desktop MMEX settings file (custom Period ranges & HTML scale) is
  usually located at:
    ~/Library/Application Support/MoneyManagerEx/mmexini.db3
  You can copy it into the "data" folder or upload it under "Browse Databases".

--------------------------------------------------------------------------------
4. STOP
--------------------------------------------------------------------------------
Press Ctrl+C in the Terminal window (or close the Terminal window) to stop the
server cleanly. Your .mmb / .emb database is never modified — every query runs
against a temporary per-request copy in your private macOS $TMPDIR with
PRAGMA query_only = ON.

--------------------------------------------------------------------------------
5. SECURITY NOTE
--------------------------------------------------------------------------------
- By default, the server listens only on 127.0.0.1 (this Mac only).
- If you open an UNENCRYPTED .mmb database, there is no password gate. Keep
  HOST=127.0.0.1 when using unencrypted databases (do not expose with
  HOST=0.0.0.0 on shared networks).
================================================================================
