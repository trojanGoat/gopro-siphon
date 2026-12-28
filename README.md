# gopro-siphon

[![Latest Release](https://img.shields.io/github/v/release/trojanGoat/gopro-siphon)](https://github.com/trojanGoat/gopro-siphon/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](pyproject.toml)

**The missing GoPro Takeout tool: bulk-download and migrate your entire GoPro Cloud / Quik Media Library at full 4K/5.3K original quality — bypass the 25-file web download limit, stream terabytes straight to Google Drive (or local/NAS storage) through a small bounded local buffer, and safely purge your GoPro Cloud library before cancelling your GoPro Subscription.**

---

## Why `gopro-siphon`?

GoPro Cloud has no official Takeout or desktop bulk export tool, and its web UI caps downloads at **25 files per ZIP**. Even worse, many DIY scripts accidentally download GoPro's compressed 1080p proxies or choke on multi-gigabyte video chapters when local disk space is tight.

`gopro-siphon` solves all three problems:

- **True 4K / 5.3K Originals (No Silent Proxy Downgrades):** Resolves GoPro's `_embedded.variations` (`source` / `baked_source`) instead of `_embedded.files` (which often points to 1080p `high_res_proxy_mp4` streams), with automatic fallback to `/media/x/zip/source`.
- **Bounded Local Staging → Cloud Offload:** Don't have 700+ GB free locally? Set `--max-staging-gb 24` and `--move-to`: `gopro-siphon` downloads into a bounded local staging cache, streams completed files directly to **Google Drive REST API v3** in **32 MiB resumable chunks** across parallel upload workers, verifies the exact remote byte size, and deletes the local copy before pulling more files.
  - Handles single oversized videos (e.g., 18 GB–25 GB `.mov` files) cleanly without deadlocking by draining the staging buffer to zero before pulling the oversized file solo.
  - Bypasses GNOME `gvfsd-google`'s multi-GB in-memory buffering slowdown and 4 GiB limit while still reusing your existing GNOME Online Accounts Google login automatically on Linux (zero OAuth app setup needed!).
- **Crash-Proof & Resumable:** Tracks completed media IDs and destination paths in `state.json`, supports HTTP `Range` resume for partial downloads, recovers mid-upload Google Drive chunk hiccups via `308` range probes, prevents filename collisions across SD-card counter resets, and drains already-staged files to Google Drive before exiting if your GoPro token expires mid-run.

## How the Pipeline Works

```mermaid
flowchart LR
    CDN["GoPro Cloud CDN\n(4K/5.3K source variations)"] --> DL["Download Workers\n(HTTP Range resume)"]
    DL -->|"Bounded by StagingBudget\n(e.g. max 24 GB)"| STAGE["Local Staging\n(downloads/YYYY-MM/)"]
    STAGE --> UP["Parallel Upload Workers\n(Drive v3 32 MiB resumable chunks)"]
    UP --> VERIFY["Verify Exact Remote Byte Size"]
    VERIFY -->|"Match confirmed"| CLEAN["Delete Local Copy +\nRecord in state.json"]
```

---

## Installation

Requires **Python 3.10+**.

### Option 1: Install via `pipx` or `pip`
```bash
# With pipx (pass --system-site-packages on Linux GNOME to reuse system python3-gi for Google Drive)
pipx install --system-site-packages git+https://github.com/trojanGoat/gopro-siphon.git

# Or install editable from a local clone
git clone https://github.com/trojanGoat/gopro-siphon.git
cd gopro-siphon
pip install -e .
```

### Option 2: Run directly from a clone (no install)
```bash
git clone https://github.com/trojanGoat/gopro-siphon.git
cd gopro-siphon
pip install -r requirements.txt
./gopro-siphon --help
```

> **Note for Linux GNOME Google Drive offload:** `gopro-siphon` talks to GNOME Online Accounts (`org.gnome.OnlineAccounts`) over session D-Bus via `PyGObject` (`python3-gi`, pre-installed on Ubuntu/Fedora GNOME desktops). On non-GNOME systems or macOS, pass an OAuth token via `GOOGLE_DRIVE_ACCESS_TOKEN` or offload to any mounted local/NAS folder.

---

## Quick Start

### 1. Grab your GoPro session token
1. Log in to [https://gopro.com/media-library](https://gopro.com/media-library) in Chrome, Brave, Edge, or Firefox.
2. Open **DevTools** (`F12` or `Ctrl+Shift+I`).
3. Locate the **`gp_access_token`** cookie:
   - **Chrome / Brave / Edge:** **Application** → **Storage** → **Cookies** → `https://gopro.com` → copy the value of **`gp_access_token`**.
   - **Firefox:** **Storage** → **Cookies** → `https://gopro.com` → copy the value of **`gp_access_token`**.
   - *(You can also paste a full `Cookie:` header or `Authorization: Bearer ...` header — `gopro-siphon` parses all three.)*
4. Save it to `token.txt` (ignored by git):
   ```bash
   echo 'PASTE_YOUR_GP_ACCESS_TOKEN_HERE' > token.txt
   chmod 600 token.txt
   ```

### 2. Preview your GoPro Cloud library (dry run)
```bash
gopro-siphon list
```

### 3. Download locally OR siphon straight to Google Drive

**Local download (videos organized into `downloads/YYYY-MM/`):**
```bash
gopro-siphon
```

**Bounded staging → Google Drive (e.g., max 24 GB local disk used at any time):**
```bash
# Using a Google Drive folder ID (from the folder's URL: drive.google.com/drive/folders/<FOLDER_ID>)
gopro-siphon --move-to "gdrive://YOUR_GOOGLE_DRIVE_FOLDER_ID" --max-staging-gb 24

# Or paste a GNOME Files GVFS Google Drive path directly — gopro-siphon extracts the folder ID
# and streams via Google Drive API v3 (bypassing gvfsd-google's slow FUSE/memory buffer!)
gopro-siphon --move-to "/run/user/1000/gvfs/google-drive:host=gmail.com,user=you/ROOT_ID/FOLDER_ID" --max-staging-gb 24
```

**Persistent defaults with `config.json`:**
Copy [config.example.json](config.example.json) to `config.json` (gitignored) so plain `gopro-siphon` runs always remember your destination and staging cap:
```json
{
  "move_to": "gdrive://YOUR_GOOGLE_DRIVE_FOLDER_ID",
  "max_staging_gb": 24.0
}
```
Then test with 2 videos before starting the full library:
```bash
gopro-siphon --limit 2
```

---

## Running Long Archives Unattended (`tmux`)

For multi-hundred-gigabyte libraries, run `gopro-siphon` inside `tmux` and watch progress cleanly:

```bash
# Start in a detached tmux session
tmux new-session -d -s gopro "gopro-siphon"

# Attach to live download & Google Drive progress bars (detach with Ctrl+B then D)
tmux attach -t gopro

# Follow clean, timestamped per-video completion entries
tail -f download.log
```

### Token Expiration & Resuming
GoPro web `gp_access_token` cookies typically last **~12–24 hours** (check the cookie's `Expires` column in DevTools). If your token expires mid-transfer:
1. `gopro-siphon` stops starting new downloads, **finishes uploading everything already staged locally** to Google Drive, cleans up local staging, and exits with code `2`.
2. Refresh `gopro.com/media-library` in your browser, paste the fresh `gp_access_token` into `token.txt`, and run `gopro-siphon` again.
3. Everything recorded in `state.json` is skipped automatically, and any partially downloaded `.part` files resume via HTTP `Range`.

### Full GoPro Cloud Exit / Pre-Cancellation Workflow
Leaving GoPro Plus / GoPro Subscription and want **100% of your videos, photos, and Quik edits out** before cancelling?

```bash
# 1. Inventory your entire GoPro Cloud library (videos + photos + edits)
gopro-siphon list --type all

# 2. Export everything at original 4K/5.3K quality (into Google Drive or local disk)
gopro-siphon --type all --move-to "gdrive://YOUR_GOOGLE_DRIVE_FOLDER_ID" --max-staging-gb 24

# 3. Once verified, wipe your GoPro Cloud library & Recently Deleted trash
gopro-siphon purge --permanent
```

### Clearing GoPro Cloud After Archiving (`purge`)
Once everything is downloaded and verified in `state.json`, you can clear your GoPro Cloud library directly before cancelling your subscription:

```bash
# Move all verified archived items to GoPro's Recently Deleted (60-day trash)
gopro-siphon purge

# Permanently delete all verified archived items AND empty Recently Deleted
gopro-siphon purge --permanent
```

> **Safety guard:** By default, `gopro-siphon purge` **refuses to delete anything** if even a single active item in your GoPro Cloud library is missing from `state.json` (override with `--include-unverified`). Interactive runs also require typing `DELETE` unless `--yes` is passed.

---

## CLI Reference

| Option | Default | Description |
| :--- | :--- | :--- |
| `download` \| `list` \| `purge` | `download` | Download media, run a dry-run inventory (`list`), or delete archived items from GoPro Cloud (`purge`). |
| `--type {videos,photos,all}` | `videos` (`all` for `purge`) | Filter which GoPro Cloud media types to include. |
| `--out PATH` | `./downloads` | Output folder (or temporary local staging directory when `--move-to` is active). |
| `--flat` | off | Place all files directly in `--out` / destination root instead of `YYYY-MM/` subfolders. |
| `--move-to`, `--gdrive-dest DEST` | from `config.json` | Offload destination: `gdrive://<FOLDER_ID>`, `google-drive://...`, GVFS Google Drive path, or local/NAS directory path. |
| `--no-move` | off | Keep files locally in `--out` even if `config.json` sets `move_to`. |
| `--max-staging-gb FLOAT` | `24.0` | Maximum local staging space in GB (`1 GB = 1e9 bytes`) before pausing new downloads until uploads free space. |
| `--workers INT` | `2` | Concurrent GoPro CDN download workers (`1`–`8`). |
| `--upload-workers INT` | `2` (Drive) / `1` (GIO) | Concurrent offload upload workers (`1`–`6`). |
| `--retries INT` | `3` | Retry attempts per file on transient download/upload errors. |
| `--limit INT` | unlimited | Cap the number of items processed in a single run (useful for smoke tests). |
| `--token STRING` | — | Pass `gp_access_token` (or `Cookie` / `Bearer` header) directly. Also checks `GOPRO_AUTH_TOKEN` env var. |
| `--token-file PATH` | `./token.txt` | Path to file containing your GoPro session token. |
| `--state-file PATH` | `./state.json` | Persistent JSON ledger tracking completed media IDs and destination paths. |
| `--config PATH` | `./config.json` | Optional JSON file supplying default `move_to` and `max_staging_gb`. |
| `--log-file PATH` | `./download.log` | Clean timestamped log of per-item completions and errors. |
| `--permanent` | off | (`purge` only) Also permanently empty GoPro's Recently Deleted trash. |
| `--yes` | off | (`purge` only) Skip interactive `DELETE` confirmation prompt. |
| `--include-unverified` | off | (`purge` only) Allow deleting active items not recorded in `state.json`. |
| `--delete-batch-size INT` | `25` | (`purge` only) Number of media IDs per `DELETE` API request. |
| `--version` | — | Print `gopro-siphon` version and exit. |

### Environment Variables
- `GOPRO_AUTH_TOKEN` (or `AUTH_TOKEN`): Alternative to `token.txt` / `--token`.
- `GOOGLE_DRIVE_ACCESS_TOKEN`: Optional explicit Google Drive OAuth2 bearer token (overrides GNOME Online Accounts D-Bus lookup on non-GNOME systems).

---

## Development & Tests

```bash
python3 -m unittest discover -s tests -v
```

## Support

This project is free. If it helps you, you can [buy me a coffee](https://buymeacoffee.com/jrazon). Thank you!

## License

[MIT](LICENSE)
