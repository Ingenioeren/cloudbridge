# CloudBridge — Universal Cloud Drive Migration Service

A resilient, **zero-disk-footprint**, resumable **any-to-any** cloud storage migration program & background service built for moving large libraries (**400 GB+**) between cloud providers without downloading the drive to disk.

## Supported Providers (Any → Any)
Every provider works as **both Source and Destination**:

| Provider Key | Service / Compatible Hosters | Auth Method | Streaming & Resume |
|---|---|---|---|
| `onedrive` | **Microsoft OneDrive** (Personal & Work/School) | OAuth2 Device Code | `/delta` incremental scan + 320 KiB resumable chunks |
| `gdrive` | **Google Drive** | OAuth2 Browser PKCE | Paginated scan + 256 KiB resumable chunks + 750 GB/24h quota guard |
| `dropbox` | **Dropbox** | OAuth2 Browser PKCE | Native delta cursor scan + 4 MiB resumable upload sessions |
| `box` | **Box** | OAuth2 Browser | Checkpointed scan + chunked upload sessions (SHA-1 verified) |
| `s3` | **AWS S3, Backblaze B2, Cloudflare R2, Wasabi, MinIO, DigitalOcean Spaces** | Access Key + Secret (SigV4) | `ListObjectsV2` cursor + 5 MiB S3 Multipart resumable uploads |
| `webdav` | **Nextcloud, ownCloud, Koofr, pCloud WebDAV, Synology NAS, Hetzner Storage Box** | Basic Auth (App Password) | Checkpointed `PROPFIND` + zero-disk async streaming `PUT` |
| `local` | **Local Folder, External USB Drive, Mapped SMB/NAS Share** | None | Direct seek/range reads + resumable `.cloudbridge.part` writes |

## Core Features
- **Zero local disk download**: Streams chunks directly in RAM (`Source HTTP Range → Destination Resumable Chunk PUT`). Even a 50 GB video uses ~8–16 MB RAM and **0 bytes** of temp disk space.
- **True mid-file & mid-scan resume**: Stores every folder, file, scan cursor, destination upload session token, and committed byte offset in SQLite (`data/transfer_state.db`). Power outages, reboots, or dropped Wi-Fi resume at the exact next byte.
- **Smart deduplication & incremental sync**: Re-runs skip already-transferred files (verifying against both local SQLite state and the destination) and pick up only new/changed files.
- **Built-in Live Web Dashboard**: Real-time progress, speed, active chunk bars, ETA, 24h volume meter, and Pause / Resume / Rescan / Retry Failed controls at `http://127.0.0.1:8765`.
- **Bandwidth throttling & quota safety**: Optional `--max-mbps` throttle + configurable rolling 24-hour upload safety cap (default `700 GB / 24h` for Google Drive's 750 GB cap; set `0` for S3/NAS/Dropbox).

---

## Quick Start

```powershell
# See all supported providers
python -m cloudbridge providers

# Generate config.yaml for any source -> destination pair, e.g.:
python -m cloudbridge init --source onedrive --dest gdrive --force
# Other examples:
#   python -m cloudbridge init --source dropbox --dest gdrive --force
#   python -m cloudbridge init --source onedrive --dest dropbox --force
#   python -m cloudbridge init --source dropbox --dest s3 --force
#   python -m cloudbridge init --source gdrive --dest webdav --force
```

Then fill in credentials in `config.yaml` **only for the two providers you chose**, authenticate (for OAuth providers), and run:

```powershell
# Authenticate OAuth providers (only needed for onedrive / gdrive / dropbox / box)
python -m cloudbridge auth onedrive
python -m cloudbridge auth gdrive
# or: python -m cloudbridge auth dropbox
# or: python -m cloudbridge auth box

# Verify both source & destination connections
python -m cloudbridge check

# Preview total files & GB (downloads 0 bytes of file data)
python -m cloudbridge scan

# Start the streaming migration + live Web Dashboard
python -m cloudbridge run --open-dashboard
```

---

## Provider Setup Guides

### Microsoft OneDrive (`onedrive`)
1. Go to [Azure Portal → App registrations](https://portal.azure.com/#view/Microsoft_AAD_RegisteredApps/ApplicationsListBlade) → **New registration** (`CloudBridge`).
2. Account types: **Accounts in any organizational directory and personal Microsoft accounts** (`common`).
3. Copy the **Application (client) ID** into `providers.onedrive.client_id`.
4. Under **Authentication → Advanced settings**, enable **Allow public client flows = Yes**.
5. Run `python -m cloudbridge auth onedrive` (automatically requests read-only `Files.Read` if OneDrive is only source, or `Files.ReadWrite` if OneDrive is destination).

### Google Drive (`gdrive`)
1. In [Google Cloud Console](https://console.cloud.google.com/), create a project and enable **Google Drive API**.
2. Configure **OAuth consent screen** (External, Testing mode) and add your Gmail under **Test users**.
3. Create **OAuth client ID → Desktop app**, download the JSON as `credentials.json` in this folder.
4. Run `python -m cloudbridge auth gdrive`.

### Dropbox (`dropbox`)
1. Go to [Dropbox App Console](https://www.dropbox.com/developers/apps) → **Create app** → **Scoped access** → **Full Dropbox**.
2. Under **Permissions**, enable `files.metadata.read`, `files.content.read` (and `files.content.write`, `files.metadata.write` if Dropbox is destination), plus `account_info.read`. Click **Submit**.
3. Under **Settings → OAuth 2 → Redirect URIs**, add: `http://127.0.0.1:53682/callback`.
4. Copy **App key** into `providers.dropbox.app_key` (App secret is optional with PKCE).
5. Run `python -m cloudbridge auth dropbox`.

### Box (`box`)
1. Go to [Box Developer Console](https://app.box.com/developers/console) → **Create New App → Custom App → User Authentication (OAuth 2.0)**.
2. Set Redirect URI to `http://127.0.0.1:53682/callback` and enable **Read and write all files and folders**.
3. Copy **Client ID** and **Client Secret** into `providers.box` and run `python -m cloudbridge auth box`.

### S3-Compatible (`s3`: AWS S3, Backblaze B2, Cloudflare R2, Wasabi, MinIO)
Fill `providers.s3` in `config.yaml` (no browser auth needed):
- **AWS S3**: leave `endpoint_url: ""`, set `region`, `bucket`, `access_key_id`, `secret_access_key`.
- **Backblaze B2**: `endpoint_url: "https://s3.us-west-004.backblazeb2.com"` (match your bucket region).
- **Cloudflare R2**: `endpoint_url: "https://<account-id>.r2.cloudflarestorage.com"`, `region: "auto"`.
- **Wasabi**: `endpoint_url: "https://s3.eu-central-1.wasabisys.com"`.

### WebDAV (`webdav`: Nextcloud, ownCloud, Koofr, pCloud, Synology, Hetzner)
Fill `providers.webdav` in `config.yaml`:
- **Nextcloud / ownCloud**: `base_url: "https://your-host/remote.php/dav/files/<username>"` + an App Password.
- **Koofr**: `base_url: "https://app.koofr.net/dav/Koofr"` + an App Password.
- **Hetzner Storage Box**: `base_url: "https://<user>.your-storagebox.de"`.

### Local / External USB / Mapped NAS (`local`)
Set `providers.local.base_path` (e.g. `D:\CloudBackup` or `\\NAS\Backups`).

---

## Run as an Auto-Resuming Windows Background Service
```powershell
.\scripts\install_windows_task.ps1
Start-ScheduledTask -TaskName "CloudBridge-MigrationService"
```
Monitor anytime at `http://127.0.0.1:8765`, or check from CLI with `python -m cloudbridge status`.
Remove when finished with `.\scripts\uninstall_windows_task.ps1`.
