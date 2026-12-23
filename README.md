# CloudBridge — Universal Cloud Drive Migration Service

A resilient, **zero-disk-footprint**, resumable **any-to-any** cloud storage migration app & background service built for moving large libraries between cloud providers without downloading the drive to disk.

Everything — provider selection, API credentials, Google `credentials.json` upload, OAuth sign-in, connection checks, bandwidth/quota tuning, scanning, pausing/resuming, and Windows background auto-start — is configurable directly inside the built-in **Web Control Center** (or interactive CLI).

---

## One-Step Launch

### Option A: Standalone Windows Executable (`CloudBridge.exe`)
Double-click **`dist/CloudBridge.exe`** (no Python required!).
- Opens the Web Control Center automatically at **`http://127.0.0.1:8765`**
- Runs quietly in your Windows System Tray (right-click the tray icon to reopen the dashboard or quit)
- Double-clicking `CloudBridge.exe` while it's already running simply re-opens the dashboard
- Stores `config.yaml` and `data/` right beside the executable (portable!)

To rebuild `CloudBridge.exe` from source:
```powershell
pip install -r requirements.txt pystray pillow pyinstaller
python scripts/build_exe.py
```

### Option B: Run from Python Source
```powershell
pip install -r requirements.txt
python -m cloudbridge
```
*(Or double-click **`Start-CloudBridge.bat`** on Windows.)*

Your browser opens automatically to **`http://127.0.0.1:8765`**, where you can:
1. Open **Setup & Accounts** → pick any **Source** and **Destination** provider.
2. Paste your credentials (or upload Google `credentials.json` directly in the UI; built-in step-by-step guides are included inside each provider card).
3. Click **Connect Account** (OneDrive Device Code with copy button, or one-click browser OAuth for Google Drive / Dropbox / Box) and **Test Both Connections**.
4. Open **Settings & Background Service** to optionally tune chunk size, concurrency, bandwidth cap, 24h quota limit, or click **Install & Enable Auto-Start** so CloudBridge resumes automatically after Windows reboots.
5. Click **Scan Source** (dry-run preview of total files & GB) and **Start Migration**!

---

## Supported Providers (Any → Any)
Every provider works as **both Source and Destination**:

| Provider Key | Service / Compatible Hosters | Auth Method | Streaming & Resume |
|---|---|---|---|
| `onedrive` | **Microsoft OneDrive** (Personal & Work/School) | OAuth2 Device Code | `/delta` incremental scan + 320 KiB resumable chunks |
| `gdrive` | **Google Drive** | OAuth2 Browser PKCE | Paginated scan + 256 KiB resumable chunks + 750 GB/24h quota guard |
| `dropbox` | **Dropbox** | OAuth2 Browser PKCE | Native delta cursor scan + 4 MiB resumable upload sessions |
| `protondrive` | **Proton Drive** (Zero-Knowledge E2EE) | Proton Email + Password (+ 2FA) | Zero-disk E2EE streaming via built-in rclone bridge |
| `jottacloud` | **Jottacloud (Jotta Drive)** | Personal Login Token (OIDC) | Auto-exchanged refresh token + zero-disk streaming |
| `pcloud` | **pCloud** (US & EU data centers) | OAuth2 Browser | Native official API — Range streaming & streaming PUT |
| `mega` | **MEGA** (Zero-Knowledge E2EE) | Email + Password | Zero-disk E2EE streaming via built-in rclone bridge |
| `icloud` | **Apple iCloud Drive** | Apple ID + Password + Trust Token | Zero-disk streaming via built-in rclone bridge |
| `box` | **Box** | OAuth2 Browser | Checkpointed scan + chunked upload sessions (SHA-1 verified) |
| `s3` | **AWS S3, Backblaze B2, Cloudflare R2, Wasabi, MinIO, DigitalOcean Spaces** | Access Key + Secret (SigV4) | `ListObjectsV2` cursor + 5 MiB S3 Multipart resumable uploads |
| `webdav` | **Nextcloud, ownCloud, Koofr, Synology NAS, Hetzner Storage Box** | Basic Auth (App Password) | Checkpointed `PROPFIND` + zero-disk async streaming `PUT` |
| `local` | **Local Folder, External USB Drive, Mapped SMB/NAS Share** | None | Direct seek/range reads + resumable `.cloudbridge.part` writes |
| `rclone` | **70+ Additional Hosters** (Koofr, Yandex Disk, Filen, Storj, Seafile, Azure Blob, GCS, FTP/SFTP, HiDrive...) | rclone Remote or Backend Config | One-click engine install inside Web UI + zero-disk streaming |

---

## Core Features
- **Zero local disk download**: Streams chunks directly in RAM (`Source HTTP Range → Destination Resumable Chunk PUT`). Even a 50 GB video uses ~8–16 MB RAM and **0 bytes** of temp disk space.
- **True mid-file & mid-scan resume**: Stores every folder, file, scan cursor, upload session token, and committed byte offset in SQLite (`data/transfer_state.db`). Power outages, reboots, or dropped Wi-Fi resume at the exact next byte.
- **Smart deduplication & incremental sync**: Re-runs skip already-transferred files (verifying against both local SQLite state and the destination) and pick up only newly added/edited files.
- **Built-in Windows Background Service**: Enable/start/stop/remove the Windows Scheduled Task directly from the Web UI (**Settings & Background Service**) or via `python -m cloudbridge service install`.
- **Quota & Bandwidth Protection**: Optional bandwidth throttle (`max_bandwidth_mbps`) + rolling 24-hour upload safety cap (default `700 GB / 24h` for Google Drive's 750 GB daily cap).

---

## Optional CLI Commands (for headless / automation use)
Everything available in the Web Control Center is also accessible from the CLI:

```powershell
python -m cloudbridge                     # Launch full Web Control Center (opens browser)
python -m cloudbridge ui --no-browser     # Launch Web Control Center headless
python -m cloudbridge setup               # Interactive terminal setup wizard
python -m cloudbridge providers           # List all supported providers
python -m cloudbridge auth <provider>     # Authenticate onedrive | gdrive | dropbox | box
python -m cloudbridge check               # Verify source & destination connections
python -m cloudbridge scan                # Preview total files & GB (0 bytes downloaded)
python -m cloudbridge run                 # Run transfer directly in terminal
python -m cloudbridge status              # Show progress from local SQLite state
python -m cloudbridge retry-failed        # Re-queue any failed files
python -m cloudbridge verify              # Print final migration audit report

# Built-in Windows background service management (no admin required)
python -m cloudbridge service status
python -m cloudbridge service install
python -m cloudbridge service start
python -m cloudbridge service stop
python -m cloudbridge service uninstall
```
