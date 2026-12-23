"""Dropbox provider (HTTP API v2) — both Source & Destination with delta cursor & 4 MiB resumable chunks."""

from __future__ import annotations

import asyncio
import json
import random
import time
from typing import Any, Callable, Dict, List, Optional

import httpx

from ..auth import OAuthManager
from ..state import FileRecord, StateStore
from .base import (
    ChunkResult,
    DownloadHandle,
    ProviderError,
    QuotaExceededError,
    ScanStats,
    SourceNotFoundError,
    StorageProvider,
    UploadSession,
    UploadSessionExpiredError,
    join_rel_path,
    matches_skip_patterns,
)

DBX_API_BASE = "https://api.dropboxapi.com/2"
DBX_CONTENT_BASE = "https://content.dropboxapi.com/2"


def _dbx_arg(obj: Dict[str, Any]) -> str:
    """Encode Dropbox-API-Arg header safely as pure ASCII JSON."""
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"))


def _format_dbx_path(rel: str) -> str:
    clean = rel.strip("/")
    return f"/{clean}" if clean else ""


def _strip_subpath(full_display_path: str, subpath: str) -> str:
    rel = full_display_path.strip("/")
    sub = subpath.strip("/")
    if not sub:
        return rel
    if rel.lower() == sub.lower():
        return ""
    if rel.lower().startswith(sub.lower() + "/"):
        return rel[len(sub) + 1 :]
    return rel


class DropboxProvider(StorageProvider):
    """Dropbox (HTTP API v2) — native delta cursors, Range streaming, and 4 MiB resumable upload sessions."""

    provider_type = "dropbox"
    display_name = "Dropbox"
    auth_mode = "oauth_browser"
    description = "Dropbox (API v2 — native incremental cursor scan & 4 MiB resumable upload sessions)"

    chunk_alignment = 4 * 1024 * 1024  # Dropbox requires 4 MiB multiples for non-final chunks
    min_chunk_size = 4 * 1024 * 1024
    max_chunk_size = 148 * 1024 * 1024  # Dropbox max 150 MiB per append call

    def __init__(
        self,
        auth: OAuthManager,
        state: StateStore,
        http_client: Optional[httpx.AsyncClient] = None,
        max_http_retries: int = 5,
    ) -> None:
        self.auth = auth
        self.state = state
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=30.0, read=180.0, write=180.0, pool=30.0),
            follow_redirects=True,
        )
        self.max_http_retries = max_http_retries

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        base_headers = dict(kwargs.pop("headers", {}) or {})
        force_refresh = False
        for attempt in range(self.max_http_retries + 1):
            token = await self.auth.get_token("dropbox", force_refresh=force_refresh)
            force_refresh = False
            headers = dict(base_headers)
            headers["Authorization"] = f"Bearer {token}"

            try:
                resp = await self._client.request(method, url, headers=headers, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"Network error calling Dropbox: {exc}") from exc
                await asyncio.sleep(min(60.0, (2 ** attempt) + random.uniform(0.2, 1.0)))
                continue

            if resp.status_code == 401 and attempt < self.max_http_retries:
                force_refresh = True
                continue

            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"Dropbox API error {resp.status_code}: {resp.text[:400]}")
                ra = resp.headers.get("Retry-After")
                delay = (
                    float(ra) + random.uniform(0.2, 1.0)
                    if ra and ra.isdigit()
                    else min(60.0, (2 ** attempt) + random.uniform(0.3, 1.5))
                )
                await asyncio.sleep(delay)
                continue

            return resp

        raise ProviderError(f"Dropbox request exhausted retries: {url}")

    async def check_connection(self) -> Dict[str, Any]:
        acc_resp = await self._request("POST", f"{DBX_API_BASE}/users/get_current_account")
        if acc_resp.status_code >= 400:
            raise ProviderError(f"Dropbox account check failed ({acc_resp.status_code}): {acc_resp.text[:300]}")
        acc = acc_resp.json()
        email = acc.get("email") or (acc.get("name") or {}).get("display_name", "Dropbox")

        space_resp = await self._request("POST", f"{DBX_API_BASE}/users/get_space_usage")
        used = 0
        total = None
        if space_resp.status_code == 200:
            sp = space_resp.json()
            used = int(sp.get("used", 0))
            alloc = sp.get("allocation") or {}
            if "allocated" in alloc:
                total = int(alloc["allocated"])
        return {
            "provider": self.display_name,
            "account": email,
            "used_bytes": used,
            "total_bytes": total,
        }

    # --- Source: Incremental Cursor Scan (/list_folder & /continue) + Range Streaming ---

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
        cursor_key = "scan_cursor:dropbox:cursor"

        if full_rescan:
            state.delete_meta(cursor_key)

        cursor = state.get_meta(cursor_key)
        state.set_meta("scan_in_progress", "1")
        try:
            has_more = True
            while has_more:
                if should_stop and should_stop():
                    break

                if cursor:
                    resp = await self._request(
                        "POST",
                        f"{DBX_API_BASE}/files/list_folder/continue",
                        json={"cursor": cursor},
                    )
                else:
                    resp = await self._request(
                        "POST",
                        f"{DBX_API_BASE}/files/list_folder",
                        json={
                            "path": _format_dbx_path(subpath),
                            "recursive": True,
                            "include_deleted": True,
                            "include_non_downloadable_files": False,
                            "limit": 2000,
                        },
                    )

                if resp.status_code == 409 and "not_found" in resp.text:
                    raise SourceNotFoundError(f"Dropbox source folder not found: {subpath or '/'}")
                if resp.status_code >= 400:
                    raise ProviderError(f"Dropbox list_folder failed ({resp.status_code}): {resp.text[:400]}")

                payload = resp.json()
                for entry in payload.get("entries", []):
                    tag = entry.get(".tag")
                    disp_path = entry.get("path_display") or entry.get("path_lower") or ""
                    rel_path = _strip_subpath(disp_path, subpath)
                    if not rel_path:
                        continue
                    parent_path = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
                    name = entry.get("name") or rel_path.rsplit("/", 1)[-1]

                    if tag == "deleted":
                        state.mark_deleted_by_path(rel_path)
                        stats.files_deleted += 1
                        continue

                    if tag == "folder":
                        state.upsert_folder(source_id=entry.get("id", f"dbx:{rel_path}"), path=rel_path, name=name)
                        stats.folders_seen += 1
                        continue

                    if tag != "file":
                        continue

                    source_id = entry.get("id") or disp_path
                    matched = matches_skip_patterns(name, rel_path, patterns)
                    status = "skipped" if matched else "pending"
                    reason = f"Matched skip pattern '{matched}'" if matched else None
                    outcome = state.upsert_discovered_file(
                        source_id=source_id,
                        path=rel_path,
                        parent_path=parent_path,
                        name=name,
                        size=int(entry.get("size", 0)),
                        modified_time=entry.get("client_modified") or entry.get("server_modified"),
                        etag=entry.get("rev") or entry.get("content_hash"),
                        sha256_hash=entry.get("content_hash"),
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
                cursor = payload.get("cursor")
                if cursor:
                    state.set_meta(cursor_key, cursor)
                has_more = bool(payload.get("has_more"))
                if on_page:
                    on_page(stats)

            if not has_more:
                state.set_meta("last_scan_completed_at", str(time.time()))
        finally:
            state.set_meta("scan_in_progress", "0")
        return stats

    async def open_download(self, record: FileRecord) -> DownloadHandle:
        resp = await self._request(
            "POST",
            f"{DBX_API_BASE}/files/get_metadata",
            json={"path": record.source_id},
        )
        if resp.status_code == 409 and "not_found" in resp.text:
            raise SourceNotFoundError(f"Dropbox file disappeared: {record.path}")
        if resp.status_code >= 400:
            raise ProviderError(f"Dropbox get_metadata failed ({resp.status_code}): {resp.text[:300]}")
        meta = resp.json()
        return DownloadHandle(source_id=record.source_id, total_size=int(meta.get("size", record.size)))

    async def read_range(self, handle: DownloadHandle, start: int, end: int) -> bytes:
        expected_len = end - start + 1
        resp = await self._request(
            "POST",
            f"{DBX_CONTENT_BASE}/files/download",
            headers={
                "Dropbox-API-Arg": _dbx_arg({"path": handle.source_id}),
                "Range": f"bytes={start}-{end}",
            },
        )
        if resp.status_code == 409 and "not_found" in resp.text:
            raise SourceNotFoundError(f"Dropbox file not found during download: {handle.source_id}")
        if resp.status_code in (200, 206):
            data = resp.content
            if resp.status_code == 200 and len(data) > expected_len:
                data = data[start : end + 1]
            if len(data) != expected_len:
                raise ProviderError(f"Dropbox short read at {start}-{end}: expected {expected_len}, got {len(data)}")
            return data
        raise ProviderError(f"Dropbox download failed ({resp.status_code}): {resp.text[:300]}")

    # --- Destination: Path-based auto-folder & 4 MiB Resumable Upload Sessions ---

    async def ensure_root(self, root_path: str) -> str:
        # Dropbox automatically creates intermediate folders on upload_session/finish!
        return root_path.strip("/")

    async def ensure_folder(self, rel_folder_path: str, dest_root_id: str) -> str:
        return join_rel_path(dest_root_id, rel_folder_path)

    def _dest_full_path(self, parent_id: str, record_name: str) -> str:
        return _format_dbx_path(join_rel_path(parent_id, record_name))

    async def find_existing(self, *, parent_id: str, rel_path: str, record: FileRecord) -> Optional[str]:
        dest_path = self._dest_full_path(parent_id, record.name)
        resp = await self._request("POST", f"{DBX_API_BASE}/files/get_metadata", json={"path": dest_path})
        if resp.status_code == 200:
            meta = resp.json()
            if meta.get(".tag") == "file" and int(meta.get("size", -1)) == record.size:
                return meta.get("id") or dest_path
        return None

    async def upload_empty(self, *, parent_id: str, rel_path: str, record: FileRecord) -> str:
        dest_path = self._dest_full_path(parent_id, record.name)
        commit: Dict[str, Any] = {"path": dest_path, "mode": "overwrite", "autorename": False, "mute": True}
        if record.modified_time:
            commit["client_modified"] = record.modified_time[:19] + "Z" if not record.modified_time.endswith("Z") else record.modified_time
        resp = await self._request(
            "POST",
            f"{DBX_CONTENT_BASE}/files/upload",
            headers={
                "Dropbox-API-Arg": _dbx_arg(commit),
                "Content-Type": "application/octet-stream",
            },
            content=b"",
        )
        if resp.status_code == 409 and "insufficient_space" in resp.text:
            raise QuotaExceededError("Dropbox storage quota exceeded")
        if resp.status_code >= 400:
            raise ProviderError(f"Dropbox empty file upload failed ({resp.status_code}): {resp.text[:300]}")
        return resp.json().get("id") or dest_path

    async def start_upload(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
        total_size: int,
    ) -> UploadSession:
        dest_path = self._dest_full_path(parent_id, record.name)
        resp = await self._request(
            "POST",
            f"{DBX_CONTENT_BASE}/files/upload_session/start",
            headers={
                "Dropbox-API-Arg": _dbx_arg({"close": False}),
                "Content-Type": "application/octet-stream",
            },
            content=b"",
        )
        if resp.status_code >= 400:
            raise ProviderError(f"Dropbox upload_session/start failed ({resp.status_code}): {resp.text[:300]}")
        sid = resp.json()["session_id"]
        token = json.dumps(
            {
                "session_id": sid,
                "dest_path": dest_path,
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
        """Probe Dropbox session offset via 0-byte append_v2 (returns 200 or 409 incorrect_offset)."""
        info = json.loads(session_token)
        sid = info["session_id"]
        resp = await self._request(
            "POST",
            f"{DBX_CONTENT_BASE}/files/upload_session/append_v2",
            headers={
                "Dropbox-API-Arg": _dbx_arg({"cursor": {"session_id": sid, "offset": expected_offset}, "close": False}),
                "Content-Type": "application/octet-stream",
            },
            content=b"",
        )
        if resp.status_code == 200:
            return UploadSession(session_token=session_token, next_offset=expected_offset)
        if resp.status_code == 409:
            try:
                err = resp.json().get("error") or {}
                if err.get(".tag") == "incorrect_offset":
                    correct = int(err["correct_offset"])
                    return UploadSession(session_token=session_token, next_offset=correct)
                if err.get(".tag") in ("not_found", "closed"):
                    return None
            except Exception:
                return None
        if resp.status_code in (404, 410):
            return None
        raise ProviderError(f"Dropbox upload probe failed ({resp.status_code}): {resp.text[:300]}")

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
        sid = info["session_id"]

        if is_final:
            commit: Dict[str, Any] = {
                "path": info["dest_path"],
                "mode": "overwrite",
                "autorename": False,
                "mute": True,
            }
            mtime = info.get("modified_time")
            if mtime:
                commit["client_modified"] = mtime[:19] + "Z" if not mtime.endswith("Z") else mtime

            resp = await self._request(
                "POST",
                f"{DBX_CONTENT_BASE}/files/upload_session/finish",
                headers={
                    "Dropbox-API-Arg": _dbx_arg({"cursor": {"session_id": sid, "offset": start}, "commit": commit}),
                    "Content-Type": "application/octet-stream",
                },
                content=chunk,
            )
            if resp.status_code == 409:
                txt = resp.text
                if "insufficient_space" in txt:
                    raise QuotaExceededError("Dropbox storage quota exceeded")
                if "not_found" in txt or "closed" in txt:
                    raise UploadSessionExpiredError(f"Dropbox upload session expired: {txt[:200]}")
            if resp.status_code >= 400:
                raise ProviderError(f"Dropbox upload_session/finish failed ({resp.status_code}): {resp.text[:400]}")
            meta = resp.json()
            return ChunkResult(completed=True, next_offset=total_size, dest_file_id=meta.get("id") or info["dest_path"])

        resp = await self._request(
            "POST",
            f"{DBX_CONTENT_BASE}/files/upload_session/append_v2",
            headers={
                "Dropbox-API-Arg": _dbx_arg({"cursor": {"session_id": sid, "offset": start}, "close": False}),
                "Content-Type": "application/octet-stream",
            },
            content=chunk,
        )
        if resp.status_code == 200:
            return ChunkResult(completed=False, next_offset=start + len(chunk))
        if resp.status_code == 409:
            err = (resp.json() or {}).get("error") or {}
            if err.get(".tag") == "incorrect_offset":
                return ChunkResult(completed=False, next_offset=int(err["correct_offset"]))
            if err.get(".tag") in ("not_found", "closed"):
                raise UploadSessionExpiredError("Dropbox upload session expired")
        raise ProviderError(f"Dropbox append_v2 failed ({resp.status_code}): {resp.text[:400]}")
