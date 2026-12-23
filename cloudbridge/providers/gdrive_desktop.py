"""Google Drive for Desktop bridge — ZERO API keys, ZERO Google Cloud Console, with smart SSD cache-space guard."""

from __future__ import annotations

import asyncio
import datetime
import mimetypes
import os
import platform
import re
import shutil
import string
import subprocess
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from ..state import FileRecord, StateStore
from .base import (
    DownloadHandle,
    ProviderError,
    ScanStats,
    SourceNotFoundError,
    StorageProvider,
    matches_skip_patterns,
)

# Common localized "My Drive" folder names mounted by Google Drive for Desktop
MY_DRIVE_NAMES = (
    "My Drive",       # English
    "Mit drev",       # Danish
    "Min enhet",      # Swedish
    "Min disk",       # Norwegian
    "Meine Ablage",   # German
    "Mon Drive",      # French
    "Mi unidad",      # Spanish
    "Il mio Drive",   # Italian
    "Mijn Drive",     # Dutch
    "Meu Drive",      # Portuguese
    "Mój dysk",       # Polish
)


def detect_gdrive_desktop_mounts() -> List[Dict[str, str]]:
    """Auto-detect mounted Google Drive for Desktop folders on Windows or macOS."""
    found: List[Dict[str, str]] = []
    seen: set[str] = set()
    sys_name = platform.system().lower()

    if sys_name == "windows":
        # Check every drive letter (G:\My Drive, H:\Mit drev, etc.)
        for letter in string.ascii_uppercase:
            if letter in ("A", "B"):
                continue
            root = Path(f"{letter}:\\")
            if not root.exists():
                continue
            for name in MY_DRIVE_NAMES:
                candidate = root / name
                try:
                    if candidate.exists() and candidate.is_dir():
                        resolved = str(candidate)
                        if resolved.lower() not in seen:
                            seen.add(resolved.lower())
                            found.append({"path": resolved, "label": f"{letter}:\\{name}"})
                except OSError:
                    continue
    elif sys_name == "darwin":
        cloud_storage = Path.home() / "Library" / "CloudStorage"
        if cloud_storage.exists():
            for child in cloud_storage.iterdir():
                if child.is_dir() and child.name.startswith("GoogleDrive-"):
                    for name in MY_DRIVE_NAMES:
                        cand = child / name
                        if cand.exists() and cand.is_dir():
                            resolved = str(cand)
                            if resolved not in seen:
                                seen.add(resolved)
                                found.append({"path": resolved, "label": f"{child.name}/{name}"})
    return found


def find_gdrive_desktop_exe() -> Optional[Path]:
    """Locate the newest installed GoogleDriveFS.exe on Windows."""
    if platform.system().lower() != "windows":
        return None
    candidates: List[Path] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        base_str = os.environ.get(env_key, "")
        if not base_str:
            continue
        root = Path(base_str) / "Google" / "Drive File Stream"
        if not root.exists():
            continue
        try:
            for child in root.iterdir():
                if child.is_dir():
                    exe = child / "GoogleDriveFS.exe"
                    if exe.exists():
                        candidates.append(exe)
        except OSError:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def try_launch_gdrive_desktop() -> bool:
    """Silently launch Google Drive for Desktop if installed on Windows (no console window)."""
    exe = find_gdrive_desktop_exe()
    if not exe:
        return False
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        subprocess.Popen(
            [str(exe)],
            cwd=str(exe.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
        return True
    except OSError:
        return False


def _drivefs_cache_root() -> Optional[Path]:
    if platform.system().lower() == "windows":
        base = Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "DriveFS"
        return base if base.exists() else None
    if platform.system().lower() == "darwin":
        base = Path.home() / "Library" / "Application Support" / "Google" / "DriveFS"
        return base if base.exists() else None
    return None


def _measure_drivefs_cache_bytes() -> int:
    root = _drivefs_cache_root()
    if not root:
        return 0
    total = 0
    try:
        for acct in root.iterdir():
            if not acct.is_dir():
                continue
            cc = acct / "content_cache"
            if not cc.exists():
                continue
            for dirpath, _dirs, files in os.walk(cc):
                for fn in files:
                    try:
                        total += os.path.getsize(os.path.join(dirpath, fn))
                    except OSError:
                        pass
    except OSError:
        return 0
    return total


_WIN_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _safe_name(name: str) -> str:
    """Sanitize characters disallowed on Windows filesystems so cloud filenames never fail on NTFS/DriveFS."""
    if os.name != "nt":
        return name
    cleaned = _WIN_BAD_CHARS.sub("_", name).rstrip(" .")
    return cleaned or "_"


def _safe_rel_path(rel_path: str) -> Path:
    parts = [_safe_name(seg) for seg in rel_path.strip("/").split("/") if seg and seg not in (".", "..")]
    return Path(*parts) if parts else Path()


def _iso_from_ts(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _ts_from_iso(iso_str: Optional[str]) -> Optional[float]:
    if not iso_str:
        return None
    try:
        return datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


class GDriveDesktopProvider(StorageProvider):
    """Google Drive via official Google Drive for Desktop mount — ZERO API keys, ZERO Cloud Console!

    Includes an automatic SSD free-space & DriveFS cache-size safety guard so migrating 400 GB+
    pauses smoothly whenever Google Drive for Desktop needs time to flush its upload cache,
    preventing your local disk from ever filling up.
    """

    provider_type = "gdrive"
    display_name = "Google Drive (Desktop — No API Keys)"
    auth_mode = "none"
    description = "Direct sync via official Google Drive for Desktop (0 API keys, smart SSD cache guard)"

    chunk_alignment = 1024 * 1024
    min_chunk_size = 1024 * 1024
    max_chunk_size = 16 * 1024 * 1024
    supports_resumable_chunks = False  # Streams directly in RAM chunks to final file (avoids syncing .part temp files)

    def __init__(
        self,
        provider_cfg: Dict[str, Any],
        state: StateStore,
    ) -> None:
        self.cfg = provider_cfg
        self.state = state
        raw = str(provider_cfg.get("desktop_mount_path", "")).strip()
        self.mount_path = Path(raw) if raw else None
        self.min_free_gb = float(provider_cfg.get("desktop_min_free_gb", 15.0) or 15.0)
        self.max_cache_gb = float(provider_cfg.get("desktop_max_cache_gb", 12.0) or 12.0)

    def _resolve_mount(self) -> Optional[Path]:
        if self.mount_path and self.mount_path.exists():
            return self.mount_path
        detected = detect_gdrive_desktop_mounts()
        if detected:
            self.mount_path = Path(detected[0]["path"])
            return self.mount_path
        return None

    async def _ensure_mount(self, wait_seconds: float = 25.0) -> Path:
        mp = self._resolve_mount()
        if mp is not None:
            return mp

        # Auto-launch Google Drive for Desktop if installed (handles Windows boot auto-resume!)
        launched = await asyncio.to_thread(try_launch_gdrive_desktop)
        if launched:
            self.state.set_meta("status_message", "Starting Google Drive for Desktop and waiting for drive to mount...")
            self.state.add_event("INFO", "Google Drive for Desktop was not mounted — launched it automatically and waiting...")
            deadline = time.time() + wait_seconds
            while time.time() < deadline:
                await asyncio.sleep(1.0)
                mp = self._resolve_mount()
                if mp is not None:
                    self.state.add_event("INFO", f"Google Drive for Desktop mounted at {mp}!")
                    return mp

        raise ProviderError(
            "Google Drive for Desktop folder not found. Make sure Google Drive for Desktop is running "
            "(or install it free from https://www.google.com/drive/download/)."
        )

    async def check_connection(self) -> Dict[str, Any]:
        mp = await self._ensure_mount()
        usage = shutil.disk_usage(mp)
        return {
            "provider": self.display_name,
            "account": str(mp),
            "used_bytes": usage.used,
            "total_bytes": usage.total,
        }

    # --- Source ---

    async def scan(
        self,
        state: StateStore,
        subpath: str = "",
        skip_patterns: Optional[List[str]] = None,
        on_page: Optional[Callable[[ScanStats], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
        full_rescan: bool = False,
    ) -> ScanStats:
        mp = await self._ensure_mount()
        scan_root = (mp / subpath.strip("/")) if subpath.strip("/") else mp
        if not scan_root.exists():
            raise SourceNotFoundError(f"Google Drive Desktop folder not found: {scan_root}")

        stats = ScanStats()
        patterns = skip_patterns or []
        state.set_meta("scan_in_progress", "1")
        try:
            for dirpath, dirnames, filenames in os.walk(scan_root):
                if should_stop and should_stop():
                    break
                rel_dir = Path(dirpath).relative_to(scan_root).as_posix()
                if rel_dir == ".":
                    rel_dir = ""

                for dname in dirnames:
                    rel_sub = f"{rel_dir}/{dname}" if rel_dir else dname
                    state.upsert_folder(source_id=rel_sub, path=rel_sub, name=dname)
                    stats.folders_seen += 1

                for fname in filenames:
                    full_p = Path(dirpath) / fname
                    rel_path = f"{rel_dir}/{fname}" if rel_dir else fname
                    # Skip Google Docs shortcut stubs (.gdoc/.gsheet/.gslides) cleanly
                    if full_p.suffix.lower() in (".gdoc", ".gsheet", ".gslides", ".gdraw", ".gform"):
                        state.upsert_discovered_file(
                            source_id=str(full_p),
                            path=rel_path,
                            parent_path=rel_dir,
                            name=fname,
                            size=0,
                            status="skipped",
                            last_error=f"Google Workspace cloud shortcut ({full_p.suffix})",
                        )
                        stats.files_skipped += 1
                        continue
                    try:
                        st = full_p.stat()
                    except OSError:
                        continue
                    mime, _ = mimetypes.guess_type(fname)
                    matched = matches_skip_patterns(fname, rel_path, patterns)
                    status = "skipped" if matched else "pending"
                    reason = f"Matched skip pattern '{matched}'" if matched else None
                    outcome = state.upsert_discovered_file(
                        source_id=str(full_p),
                        path=rel_path,
                        parent_path=rel_dir,
                        name=fname,
                        size=st.st_size,
                        mime_type=mime,
                        created_time=_iso_from_ts(st.st_ctime),
                        modified_time=_iso_from_ts(st.st_mtime),
                        etag=f"{st.st_size}:{int(st.st_mtime_ns)}",
                        status=status,
                        last_error=reason,
                    )
                    if outcome == "inserted":
                        stats.files_added += 1
                    elif outcome == "updated":
                        stats.files_updated += 1
                    elif outcome == "skipped":
                        stats.files_skipped += 1
                    else:
                        stats.files_unchanged += 1

                stats.pages_fetched += 1
                if on_page:
                    on_page(stats)
                await asyncio.sleep(0)

            state.set_meta("last_scan_completed_at", str(time.time()))
        finally:
            state.set_meta("scan_in_progress", "0")
        return stats

    async def open_download(self, record: FileRecord) -> DownloadHandle:
        p = Path(record.source_id)
        if not p.exists():
            raise SourceNotFoundError(f"Google Drive Desktop file not found: {p}")
        return DownloadHandle(source_id=record.source_id, total_size=p.stat().st_size)

    async def read_range(self, handle: DownloadHandle, start: int, end: int) -> bytes:
        p = Path(handle.source_id)
        if not p.exists():
            raise SourceNotFoundError(f"Google Drive Desktop file vanished: {p}")
        length = end - start + 1

        def _read() -> bytes:
            with p.open("rb") as fh:
                fh.seek(start)
                return fh.read(length)

        data = await asyncio.to_thread(_read)
        if len(data) != length:
            raise ProviderError(f"Short read on Google Drive Desktop at {start}-{end}")
        return data

    # --- Destination with Smart SSD & DriveFS Cache Guard ---

    async def _wait_for_cache_headroom(self, needed_bytes: int) -> None:
        """Pause gently if local C: drive free space is low OR Google DriveFS upload cache is full."""
        cache_root = _drivefs_cache_root()
        if not cache_root:
            return

        min_free_bytes = int(self.min_free_gb * 1024 * 1024 * 1024)
        max_cache_bytes = int(self.max_cache_gb * 1024 * 1024 * 1024)
        logged = False

        while True:
            free_bytes = shutil.disk_usage(cache_root).free
            cache_bytes = await asyncio.to_thread(_measure_drivefs_cache_bytes)

            free_ok = (free_bytes - needed_bytes) >= min_free_bytes
            cache_ok = (max_cache_bytes <= 0) or (cache_bytes < max_cache_bytes)

            if free_ok and cache_ok:
                if logged:
                    self.state.set_meta("status_message", "Google Drive cache cleared — resuming transfers")
                return

            if not logged:
                msg = (
                    f"Pausing briefly so Google Drive Desktop can flush uploads "
                    f"(cache: {cache_bytes / (1024**3):.1f} GB / {self.max_cache_gb:.0f} GB, "
                    f"free disk: {free_bytes / (1024**3):.1f} GB)..."
                )
                self.state.set_meta("status_message", msg)
                self.state.add_event("INFO", msg)
                logged = True

            await asyncio.sleep(5.0)

    async def ensure_root(self, root_path: str) -> str:
        mp = await self._ensure_mount()
        target = (mp / _safe_rel_path(root_path)) if root_path.strip("/") else mp
        target.mkdir(parents=True, exist_ok=True)
        return str(target)

    async def ensure_folder(self, rel_folder_path: str, dest_root_id: str) -> str:
        target = (
            Path(dest_root_id) / _safe_rel_path(rel_folder_path)
            if rel_folder_path.strip("/")
            else Path(dest_root_id)
        )
        target.mkdir(parents=True, exist_ok=True)
        return str(target)

    async def find_existing(self, *, parent_id: str, rel_path: str, record: FileRecord) -> Optional[str]:
        dest = Path(parent_id) / _safe_name(record.name)
        try:
            if dest.exists() and dest.is_file() and dest.stat().st_size == record.size:
                return str(dest)
        except OSError:
            pass
        return None

    async def upload_empty(self, *, parent_id: str, rel_path: str, record: FileRecord) -> str:
        dest = Path(parent_id) / _safe_name(record.name)
        dest.write_bytes(b"")
        mtime = _ts_from_iso(record.modified_time)
        if mtime:
            try:
                os.utime(dest, (mtime, mtime))
            except OSError:
                pass
        return str(dest)

    async def upload_stream(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
        total_size: int,
        chunks: AsyncIterator[bytes],
    ) -> str:
        await self._wait_for_cache_headroom(total_size)
        dest = Path(parent_id) / _safe_name(record.name)

        # Stream chunks directly to Google Drive for Desktop virtual file (bounded RAM!)
        fh = dest.open("wb")
        try:
            async for chunk in chunks:
                await asyncio.to_thread(fh.write, chunk)
            await asyncio.to_thread(fh.flush)
        except BaseException:
            fh.close()
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        else:
            fh.close()

        mtime = _ts_from_iso(record.modified_time)
        if mtime:
            try:
                os.utime(dest, (mtime, mtime))
            except OSError:
                pass
        return str(dest)
