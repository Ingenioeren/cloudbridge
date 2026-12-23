"""Google Drive provider (Drive API v3) — both Source & Destination."""

from __future__ import annotations

import asyncio
import json
import random
import re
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
    matches_skip_patterns,
)

DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
_RANGE_RE = re.compile(r"bytes=0-(\d+)")


def _escape_drive_query(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _extract_error_reason(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        errors = data.get("error", {}).get("errors", [])
        if errors:
            return str(errors[0].get("reason", ""))
        return str(data.get("error", {}).get("message", ""))
    except Exception:
        return resp.text[:200]


class GDriveProvider(StorageProvider):
    """Google Drive (Drive API v3) — resumable 256 KiB chunk uploads & paginated source streaming."""

    provider_type = "gdrive"
    display_name = "Google Drive"
    auth_mode = "oauth_browser"
    description = "Google Drive (Drive API v3 — 256 KiB resumable chunks, 750 GB/24h quota aware)"

    chunk_alignment = 256 * 1024
    min_chunk_size = 256 * 1024
    max_chunk_size = 64 * 1024 * 1024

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
        self._folder_locks: Dict[str, asyncio.Lock] = {}
        self._folder_locks_guard = asyncio.Lock()

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _get_folder_lock(self, key: str) -> asyncio.Lock:
        async with self._folder_locks_guard:
            lock = self._folder_locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._folder_locks[key] = lock
            return lock

    async def _request(
        self,
        method: str,
        url: str,
        *,
        include_auth: bool = True,
        **kwargs: Any,
    ) -> httpx.Response:
        base_headers = dict(kwargs.pop("headers", {}) or {})
        force_refresh = False
        for attempt in range(self.max_http_retries + 1):
            headers = dict(base_headers)
            if include_auth:
                token = await self.auth.get_token("gdrive", force_refresh=force_refresh)
                force_refresh = False
                headers["Authorization"] = f"Bearer {token}"

            try:
                resp = await self._client.request(method, url, headers=headers, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"Network error calling Google Drive: {exc}") from exc
                await asyncio.sleep(min(60.0, (2 ** attempt) + random.uniform(0.2, 1.0)))
                continue

            if resp.status_code == 401 and include_auth and attempt < self.max_http_retries:
                force_refresh = True
                continue

            if resp.status_code == 403:
                reason = _extract_error_reason(resp)
                if reason in ("storageQuotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded"):
                    raise QuotaExceededError(f"Google Drive quota limit hit ({reason}): {resp.text[:300]}")
                if reason in ("userRateLimitExceeded", "rateLimitExceeded", "sharingRateLimitExceeded"):
                    if attempt >= self.max_http_retries:
                        raise ProviderError(f"Google Drive rate limit persisted ({reason})")
                    await asyncio.sleep(min(64.0, (2 ** attempt) + random.uniform(0.5, 2.0)))
                    continue

            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"Google Drive error {resp.status_code}: {resp.text[:400]}")
                ra = resp.headers.get("Retry-After")
                delay = (
                    float(ra) + random.uniform(0.2, 1.0)
                    if ra and ra.isdigit()
                    else min(64.0, (2 ** attempt) + random.uniform(0.5, 2.0))
                )
                await asyncio.sleep(delay)
                continue

            return resp

        raise ProviderError(f"Google Drive request exhausted retries: {url}")

    async def check_connection(self) -> Dict[str, Any]:
        resp = await self._request("GET", f"{DRIVE_API_BASE}/about?fields=user,storageQuota")
        if resp.status_code >= 400:
            raise ProviderError(f"Google Drive connection check failed ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        q = data.get("storageQuota") or {}
        return {
            "provider": self.display_name,
            "account": (data.get("user") or {}).get("emailAddress", "Google Drive"),
            "used_bytes": int(q.get("usage", 0)),
            "total_bytes": int(q["limit"]) if q.get("limit") else None,
        }

    # --- Source: Recursive Checkpointed Folder Queue Scan & Range Streaming ---

    async def _resolve_folder_id_by_path(self, subpath: str) -> str:
        clean = subpath.strip("/")
        if not clean:
            return "root"
        parent_id = "root"
        for seg in clean.split("/"):
            escaped = _escape_drive_query(seg)
            q = (
                f"name = '{escaped}' and '{parent_id}' in parents "
                f"and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
            )
            resp = await self._request("GET", f"{DRIVE_API_BASE}/files", params={"q": q, "fields": "files(id)", "pageSize": 1})
            files = resp.json().get("files", []) if resp.status_code == 200 else []
            if not files:
                raise SourceNotFoundError(f"Google Drive source folder not found: {subpath}")
            parent_id = files[0]["id"]
        return parent_id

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
        cursor_key = "scan_cursor:gdrive:queue"

        if full_rescan:
            state.delete_meta(cursor_key)

        saved_queue = state.get_meta(cursor_key)
        if saved_queue:
            queue: List[Dict[str, Any]] = json.loads(saved_queue)
        else:
            root_id = await self._resolve_folder_id_by_path(subpath)
            queue = [{"folder_id": root_id, "rel_path": "", "page_token": None}]

        state.set_meta("scan_in_progress", "1")
        try:
            while queue:
                if should_stop and should_stop():
                    break
                cur = queue[0]
                folder_id = cur["folder_id"]
                rel_folder = cur["rel_path"]
                page_token = cur.get("page_token")

                params: Dict[str, Any] = {
                    "q": f"'{folder_id}' in parents and trashed = false",
                    "fields": "nextPageToken,files(id,name,mimeType,size,createdTime,modifiedTime,sha1Checksum,sha256Checksum,md5Checksum)",
                    "pageSize": 1000,
                    "spaces": "drive",
                }
                if page_token:
                    params["pageToken"] = page_token

                resp = await self._request("GET", f"{DRIVE_API_BASE}/files", params=params)
                if resp.status_code >= 400:
                    raise ProviderError(f"Google Drive scan error ({resp.status_code}): {resp.text[:300]}")
                payload = resp.json()

                for item in payload.get("files", []):
                    item_id = item["id"]
                    name = item.get("name", "")
                    mime = item.get("mimeType", "")
                    rel_path = f"{rel_folder}/{name}" if rel_folder else name

                    if mime == "application/vnd.google-apps.folder":
                        state.upsert_folder(source_id=item_id, path=rel_path, name=name, parent_source_id=folder_id)
                        queue.append({"folder_id": item_id, "rel_path": rel_path, "page_token": None})
                        stats.folders_seen += 1
                        continue

                    if mime.startswith("application/vnd.google-apps."):
                        state.upsert_discovered_file(
                            source_id=item_id,
                            path=rel_path,
                            parent_path=rel_folder,
                            name=name,
                            size=0,
                            mime_type=mime,
                            created_time=item.get("createdTime"),
                            modified_time=item.get("modifiedTime"),
                            status="skipped",
                            last_error=f"Google Workspace cloud document ({mime}) — export separately via Google Takeout/Docs",
                        )
                        stats.files_skipped += 1
                        continue

                    matched = matches_skip_patterns(name, rel_path, patterns)
                    status = "skipped" if matched else "pending"
                    reason = f"Matched skip pattern '{matched}'" if matched else None
                    outcome = state.upsert_discovered_file(
                        source_id=item_id,
                        path=rel_path,
                        parent_path=rel_folder,
                        name=name,
                        size=int(item.get("size", 0)),
                        mime_type=mime,
                        created_time=item.get("createdTime"),
                        modified_time=item.get("modifiedTime"),
                        sha1_hash=item.get("sha1Checksum"),
                        sha256_hash=item.get("sha256Checksum"),
                        etag=item.get("md5Checksum"),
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
                next_tok = payload.get("nextPageToken")
                if next_tok:
                    cur["page_token"] = next_tok
                else:
                    queue.pop(0)

                if queue:
                    state.set_meta(cursor_key, json.dumps(queue))
                else:
                    state.delete_meta(cursor_key)

                if on_page:
                    on_page(stats)

            if not queue:
                state.set_meta("last_scan_completed_at", str(time.time()))
        finally:
            state.set_meta("scan_in_progress", "0")
        return stats

    async def open_download(self, record: FileRecord) -> DownloadHandle:
        resp = await self._request("GET", f"{DRIVE_API_BASE}/files/{record.source_id}", params={"fields": "id,size"})
        if resp.status_code == 404:
            raise SourceNotFoundError(f"Google Drive file not found: {record.source_id}")
        if resp.status_code >= 400:
            raise ProviderError(f"Google Drive file info error ({resp.status_code}): {resp.text[:300]}")
        size = int(resp.json().get("size", record.size))
        return DownloadHandle(
            source_id=record.source_id,
            total_size=size,
            download_url=f"{DRIVE_API_BASE}/files/{record.source_id}?alt=media",
        )

    async def read_range(self, handle: DownloadHandle, start: int, end: int) -> bytes:
        expected_len = end - start + 1
        assert handle.download_url is not None
        resp = await self._request(
            "GET",
            handle.download_url,
            include_auth=True,
            headers={"Range": f"bytes={start}-{end}"},
        )
        if resp.status_code == 404:
            raise SourceNotFoundError(f"Google Drive file vanished: {handle.source_id}")
        if resp.status_code in (200, 206):
            data = resp.content
            if resp.status_code == 200 and len(data) > expected_len:
                data = data[start : end + 1]
            if len(data) != expected_len:
                raise ProviderError(f"Google Drive short read at {start}-{end}: expected {expected_len}, got {len(data)}")
            return data
        raise ProviderError(f"Google Drive range download failed ({resp.status_code}): {resp.text[:300]}")

    # --- Destination: Folders, Deduplication & Resumable Chunked Upload ---

    async def ensure_root(self, root_path: str) -> str:
        clean = root_path.strip("/")
        if not clean:
            return "root"
        cached = self.state.get_meta(f"dest_root:gdrive:{clean}")
        if cached:
            return cached
        parent_id = "root"
        acc = ""
        for seg in clean.split("/"):
            acc = f"{acc}/{seg}" if acc else seg
            parent_id = await self._find_or_create_folder(seg, parent_id, f"__root__/{acc}")
        self.state.set_meta(f"dest_root:gdrive:{clean}", parent_id)
        return parent_id

    async def ensure_folder(self, rel_folder_path: str, dest_root_id: str) -> str:
        clean = rel_folder_path.strip("/")
        if not clean:
            return dest_root_id
        cached = self.state.get_folder_dest_id(clean)
        if cached:
            return cached
        parent_id = dest_root_id
        current_path = ""
        for seg in clean.split("/"):
            current_path = f"{current_path}/{seg}" if current_path else seg
            cached_seg = self.state.get_folder_dest_id(current_path)
            if cached_seg:
                parent_id = cached_seg
                continue
            parent_id = await self._find_or_create_folder(seg, parent_id, current_path)
            self.state.set_folder_dest_id(current_path, parent_id)
        return parent_id

    async def _find_or_create_folder(self, name: str, parent_id: str, cache_key: str) -> str:
        lock = await self._get_folder_lock(cache_key)
        async with lock:
            if not cache_key.startswith("__root__/"):
                cached = self.state.get_folder_dest_id(cache_key)
                if cached:
                    return cached

            escaped = _escape_drive_query(name)
            q = (
                f"name = '{escaped}' and '{parent_id}' in parents "
                f"and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
            )
            resp = await self._request(
                "GET",
                f"{DRIVE_API_BASE}/files",
                params={"q": q, "fields": "files(id,name)", "pageSize": 1, "spaces": "drive"},
            )
            if resp.status_code >= 400:
                raise ProviderError(f"Google Drive folder lookup failed ({resp.status_code}): {resp.text[:300]}")
            files = resp.json().get("files", [])
            if files:
                return files[0]["id"]

            create_resp = await self._request(
                "POST",
                f"{DRIVE_API_BASE}/files",
                params={"fields": "id"},
                json={"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]},
            )
            if create_resp.status_code >= 400:
                raise ProviderError(f"Google Drive folder create failed ({create_resp.status_code}): {create_resp.text[:300]}")
            return create_resp.json()["id"]

    async def find_existing(self, *, parent_id: str, rel_path: str, record: FileRecord) -> Optional[str]:
        escaped = _escape_drive_query(record.name)
        q = (
            f"name = '{escaped}' and '{parent_id}' in parents "
            f"and mimeType != 'application/vnd.google-apps.folder' and trashed = false"
        )
        resp = await self._request(
            "GET",
            f"{DRIVE_API_BASE}/files",
            params={"q": q, "fields": "files(id,name,size,sha256Checksum,appProperties)", "pageSize": 10, "spaces": "drive"},
        )
        if resp.status_code >= 400:
            return None

        for cand in resp.json().get("files", []):
            cand_size = int(cand.get("size", -1))
            props = cand.get("appProperties") or {}
            if props.get("source_id") == record.source_id and cand_size == record.size:
                return cand["id"]
            if record.sha256_hash and cand.get("sha256Checksum"):
                if cand["sha256Checksum"].lower() == record.sha256_hash.lower():
                    return cand["id"]
            if cand_size == record.size:
                return cand["id"]
        return None

    async def upload_empty(self, *, parent_id: str, rel_path: str, record: FileRecord) -> str:
        metadata: Dict[str, Any] = {
            "name": record.name,
            "parents": [parent_id],
            "appProperties": {"source_id": record.source_id[:120]},
        }
        if record.mime_type:
            metadata["mimeType"] = record.mime_type
        if record.created_time:
            metadata["createdTime"] = record.created_time
        if record.modified_time:
            metadata["modifiedTime"] = record.modified_time

        resp = await self._request("POST", f"{DRIVE_API_BASE}/files", params={"fields": "id"}, json=metadata)
        if resp.status_code >= 400:
            raise ProviderError(f"Google Drive 0-byte file create failed ({resp.status_code}): {resp.text[:300]}")
        return resp.json()["id"]

    async def start_upload(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
        total_size: int,
    ) -> UploadSession:
        metadata: Dict[str, Any] = {
            "name": record.name,
            "parents": [parent_id],
            "appProperties": {"source_id": record.source_id[:120]},
        }
        if record.created_time:
            metadata["createdTime"] = record.created_time
        if record.modified_time:
            metadata["modifiedTime"] = record.modified_time

        resp = await self._request(
            "POST",
            f"{DRIVE_UPLOAD_BASE}/files",
            params={"uploadType": "resumable", "fields": "id,size"},
            headers={
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": record.mime_type or "application/octet-stream",
                "X-Upload-Content-Length": str(total_size),
            },
            content=json.dumps(metadata).encode("utf-8"),
        )
        if resp.status_code >= 400:
            raise ProviderError(f"Google Drive resumable init failed ({resp.status_code}): {resp.text[:400]}")
        location = resp.headers.get("Location") or resp.headers.get("location")
        if not location:
            raise ProviderError("Google Drive resumable init returned no Location header")
        return UploadSession(session_token=location, next_offset=0)

    async def resume_upload(
        self,
        *,
        session_token: str,
        total_size: int,
        expected_offset: int,
    ) -> Optional[UploadSession]:
        resp = await self._request(
            "PUT",
            session_token,
            include_auth=False,
            headers={"Content-Length": "0", "Content-Range": f"bytes */{total_size}"},
        )
        if resp.status_code in (200, 201):
            return UploadSession(
                session_token=session_token,
                next_offset=total_size,
                completed=True,
                dest_file_id=resp.json().get("id"),
            )
        if resp.status_code == 308:
            rng = resp.headers.get("Range") or resp.headers.get("range")
            if rng:
                m = _RANGE_RE.search(rng)
                if m:
                    return UploadSession(session_token=session_token, next_offset=int(m.group(1)) + 1)
            return UploadSession(session_token=session_token, next_offset=0)
        if resp.status_code in (404, 410):
            return None
        raise ProviderError(f"Google Drive upload probe failed ({resp.status_code}): {resp.text[:300]}")

    async def upload_chunk(
        self,
        *,
        session_token: str,
        chunk: bytes,
        start: int,
        total_size: int,
        is_final: bool,
    ) -> ChunkResult:
        end = start + len(chunk) - 1
        resp = await self._request(
            "PUT",
            session_token,
            include_auth=False,
            headers={
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {start}-{end}/{total_size}",
            },
            content=chunk,
        )
        if resp.status_code in (200, 201):
            return ChunkResult(completed=True, next_offset=total_size, dest_file_id=resp.json().get("id"))
        if resp.status_code == 308:
            rng = resp.headers.get("Range") or resp.headers.get("range")
            next_off = end + 1
            if rng:
                m = _RANGE_RE.search(rng)
                if m:
                    next_off = int(m.group(1)) + 1
            return ChunkResult(completed=False, next_offset=next_off)
        if resp.status_code in (404, 410):
            raise UploadSessionExpiredError(f"Google Drive upload session expired ({resp.status_code})")
        raise ProviderError(f"Google Drive chunk upload failed ({resp.status_code}): {resp.text[:400]}")
