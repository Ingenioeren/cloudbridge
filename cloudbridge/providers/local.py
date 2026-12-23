"""Local filesystem / External Drive / Mapped NAS provider — both Source & Destination."""

from __future__ import annotations

import asyncio
import datetime
import json
import mimetypes
import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..state import FileRecord, StateStore
from .base import (
    ChunkResult,
    DownloadHandle,
    ProviderError,
    ScanStats,
    SourceNotFoundError,
    StorageProvider,
    UploadSession,
    join_rel_path,
    matches_skip_patterns,
)


def _iso_from_ts(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _ts_from_iso(iso_str: Optional[str]) -> Optional[float]:
    if not iso_str:
        return None
    try:
        return datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


class LocalProvider(StorageProvider):
    """Local folder, external USB drive, or mapped SMB/NAS network share."""

    provider_type = "local"
    display_name = "Local / Network Drive"
    auth_mode = "none"
    description = "Local folder, external USB drive, or mapped SMB/NAS share (mid-file resumable .part writes)"

    chunk_alignment = 1024 * 1024
    min_chunk_size = 256 * 1024
    max_chunk_size = 64 * 1024 * 1024

    def __init__(self, provider_cfg: Dict[str, Any], state: StateStore) -> None:
        self.state = state
        raw_base = str(provider_cfg.get("base_path", "")).strip()
        self.base_path = Path(raw_base).expanduser() if raw_base else Path.cwd()

    async def check_connection(self) -> Dict[str, Any]:
        self.base_path.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(self.base_path)
        return {
            "provider": self.display_name,
            "account": str(self.base_path.resolve()),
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
        stats = ScanStats()
        patterns = skip_patterns or []
        scan_root = (self.base_path / subpath.strip("/")) if subpath.strip("/") else self.base_path
        if not scan_root.exists():
            raise SourceNotFoundError(f"Local source folder does not exist: {scan_root}")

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
                    if fname.endswith(".cloudbridge.part"):
                        continue
                    full_p = Path(dirpath) / fname
                    rel_path = f"{rel_dir}/{fname}" if rel_dir else fname
                    st = full_p.stat()
                    mime, _ = mimetypes.guess_type(fname)
                    matched = matches_skip_patterns(fname, rel_path, patterns)
                    status = "skipped" if matched else "pending"
                    reason = f"Matched skip pattern '{matched}'" if matched else None
                    outcome = state.upsert_discovered_file(
                        source_id=str(full_p.resolve()),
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
            raise SourceNotFoundError(f"Local file not found: {p}")
        return DownloadHandle(source_id=record.source_id, total_size=p.stat().st_size)

    async def read_range(self, handle: DownloadHandle, start: int, end: int) -> bytes:
        p = Path(handle.source_id)
        if not p.exists():
            raise SourceNotFoundError(f"Local file vanished: {p}")
        length = end - start + 1

        def _read() -> bytes:
            with p.open("rb") as fh:
                fh.seek(start)
                return fh.read(length)

        data = await asyncio.to_thread(_read)
        if len(data) != length:
            raise ProviderError(f"Local short read at {start}-{end}: expected {length}, got {len(data)}")
        return data

    # --- Destination ---

    async def ensure_root(self, root_path: str) -> str:
        target = (self.base_path / root_path.strip("/")) if root_path.strip("/") else self.base_path
        target.mkdir(parents=True, exist_ok=True)
        return str(target.resolve())

    async def ensure_folder(self, rel_folder_path: str, dest_root_id: str) -> str:
        target = Path(dest_root_id) / rel_folder_path.strip("/") if rel_folder_path.strip("/") else Path(dest_root_id)
        target.mkdir(parents=True, exist_ok=True)
        return str(target.resolve())

    async def find_existing(self, *, parent_id: str, rel_path: str, record: FileRecord) -> Optional[str]:
        dest = Path(parent_id) / record.name
        if dest.exists() and dest.is_file() and dest.stat().st_size == record.size:
            return str(dest.resolve())
        return None

    async def upload_empty(self, *, parent_id: str, rel_path: str, record: FileRecord) -> str:
        dest = Path(parent_id) / record.name
        dest.write_bytes(b"")
        mtime = _ts_from_iso(record.modified_time)
        if mtime:
            os.utime(dest, (mtime, mtime))
        return str(dest.resolve())

    async def start_upload(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
        total_size: int,
    ) -> UploadSession:
        final_path = Path(parent_id) / record.name
        part_path = Path(parent_id) / f"{record.name}.cloudbridge.part"
        part_path.write_bytes(b"")
        token = json.dumps(
            {
                "part_path": str(part_path),
                "final_path": str(final_path),
                "modified_time": record.modified_time,
            }
        )
        return UploadSession(session_token=token, next_offset=0)

    async def resume_upload(
        self,
        *,
        session_token: str,
        total_size: int,
        expected_offset: int,
    ) -> Optional[UploadSession]:
        info = json.loads(session_token)
        part_path = Path(info["part_path"])
        if not part_path.exists():
            return None
        current_size = part_path.stat().st_size
        return UploadSession(session_token=session_token, next_offset=min(current_size, total_size))

    async def upload_chunk(
        self,
        *,
        session_token: str,
        chunk: bytes,
        start: int,
        total_size: int,
        is_final: bool,
    ) -> ChunkResult:
        info = json.loads(session_token)
        part_path = Path(info["part_path"])
        final_path = Path(info["final_path"])

        def _write() -> None:
            mode = "r+b" if part_path.exists() else "wb"
            with part_path.open(mode) as fh:
                fh.seek(start)
                fh.write(chunk)
                fh.truncate(start + len(chunk))

        await asyncio.to_thread(_write)
        next_off = start + len(chunk)

        if not is_final:
            return ChunkResult(completed=False, next_offset=next_off)

        os.replace(part_path, final_path)
        mtime = _ts_from_iso(info.get("modified_time"))
        if mtime:
            os.utime(final_path, (mtime, mtime))
        return ChunkResult(completed=True, next_offset=total_size, dest_file_id=str(final_path.resolve()))
