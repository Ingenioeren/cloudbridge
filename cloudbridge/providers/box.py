"""Box provider (Box Content API v2.0) — both Source & Destination with chunked upload sessions."""

from __future__ import annotations

import asyncio
import base64
import hashlib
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
    matches_skip_patterns,
)

BOX_API_BASE = "https://api.box.com/2.0"
BOX_UPLOAD_BASE = "https://upload.box.com/api/2.0"
BOX_CHUNKED_THRESHOLD = 20 * 1024 * 1024  # Box requires >= 20 MB for chunked upload sessions


class BoxProvider(StorageProvider):
    """Box (Content API v2.0) — resumable chunked uploads for >=20 MB files, direct multipart for smaller files."""

    provider_type = "box"
    display_name = "Box"
    auth_mode = "oauth_browser"
    description = "Box (API v2.0 — recursive checkpointed scan, Range streaming & chunked upload sessions)"

    chunk_alignment = 8 * 1024 * 1024
    min_chunk_size = 8 * 1024 * 1024
    max_chunk_size = 32 * 1024 * 1024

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

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        base_headers = dict(kwargs.pop("headers", {}) or {})
        force_refresh = False
        for attempt in range(self.max_http_retries + 1):
            token = await self.auth.get_token("box", force_refresh=force_refresh)
            force_refresh = False
            headers = dict(base_headers)
            headers["Authorization"] = f"Bearer {token}"

            try:
                resp = await self._client.request(method, url, headers=headers, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"Network error calling Box: {exc}") from exc
                await asyncio.sleep(min(60.0, (2 ** attempt) + random.uniform(0.2, 1.0)))
                continue

            if resp.status_code == 401 and attempt < self.max_http_retries:
                force_refresh = True
                continue

            if resp.status_code == 403 and "storage_limit_exceeded" in resp.text:
                raise QuotaExceededError(f"Box storage quota exceeded: {resp.text[:300]}")

            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"Box API error {resp.status_code}: {resp.text[:400]}")
                ra = resp.headers.get("Retry-After")
                delay = float(ra) + 0.3 if ra and ra.isdigit() else min(60.0, (2 ** attempt) + random.uniform(0.3, 1.5))
                await asyncio.sleep(delay)
                continue

            return resp

        raise ProviderError(f"Box request exhausted retries: {url}")

    async def check_connection(self) -> Dict[str, Any]:
        resp = await self._request("GET", f"{BOX_API_BASE}/users/me?fields=name,login,space_amount,space_used")
        if resp.status_code >= 400:
            raise ProviderError(f"Box connection check failed ({resp.status_code}): {resp.text[:300]}")
        u = resp.json()
        return {
            "provider": self.display_name,
            "account": u.get("login") or u.get("name", "Box"),
            "used_bytes": int(u.get("space_used", 0)),
            "total_bytes": int(u["space_amount"]) if u.get("space_amount") else None,
        }

    # --- Source: Checkpointed Recursive Folder Scan & Range Streaming ---

    async def _resolve_folder_by_path(self, subpath: str) -> str:
        clean = subpath.strip("/")
        if not clean:
            return "0"
        cur_id = "0"
        for seg in clean.split("/"):
            offset = 0
            found = None
            while True:
                resp = await self._request(
                    "GET",
                    f"{BOX_API_BASE}/folders/{cur_id}/items",
                    params={"fields": "id,type,name", "limit": 1000, "offset": offset},
                )
                if resp.status_code >= 400:
                    raise ProviderError(f"Box folder lookup failed ({resp.status_code})")
                data = resp.json()
                entries = data.get("entries", [])
                for e in entries:
                    if e.get("type") == "folder" and e.get("name") == seg:
                        found = e["id"]
                        break
                if found or offset + len(entries) >= int(data.get("total_count", 0)) or not entries:
                    break
                offset += len(entries)
            if not found:
                raise SourceNotFoundError(f"Box source folder not found: {subpath}")
            cur_id = found
        return cur_id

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
        cursor_key = "scan_cursor:box:queue"

        if full_rescan:
            state.delete_meta(cursor_key)

        saved = state.get_meta(cursor_key)
        if saved:
            queue: List[Dict[str, Any]] = json.loads(saved)
        else:
            root_id = await self._resolve_folder_by_path(subpath)
            queue = [{"folder_id": root_id, "rel_path": "", "offset": 0}]

        state.set_meta("scan_in_progress", "1")
        try:
            while queue:
                if should_stop and should_stop():
                    break
                cur = queue[0]
                folder_id = cur["folder_id"]
                rel_folder = cur["rel_path"]
                offset = int(cur.get("offset", 0))

                resp = await self._request(
                    "GET",
                    f"{BOX_API_BASE}/folders/{folder_id}/items",
                    params={
                        "fields": "id,type,name,size,sha1,etag,content_created_at,content_modified_at",
                        "limit": 1000,
                        "offset": offset,
                    },
                )
                if resp.status_code >= 400:
                    raise ProviderError(f"Box folder listing failed ({resp.status_code}): {resp.text[:300]}")
                payload = resp.json()
                entries = payload.get("entries", [])

                for e in entries:
                    etype = e.get("type")
                    name = e.get("name", "")
                    rel_path = f"{rel_folder}/{name}" if rel_folder else name
                    if etype == "folder":
                        state.upsert_folder(source_id=e["id"], path=rel_path, name=name, parent_source_id=folder_id)
                        queue.append({"folder_id": e["id"], "rel_path": rel_path, "offset": 0})
                        stats.folders_seen += 1
                    elif etype == "file":
                        matched = matches_skip_patterns(name, rel_path, patterns)
                        status = "skipped" if matched else "pending"
                        reason = f"Matched skip pattern '{matched}'" if matched else None
                        outcome = state.upsert_discovered_file(
                            source_id=e["id"],
                            path=rel_path,
                            parent_path=rel_folder,
                            name=name,
                            size=int(e.get("size", 0)),
                            created_time=e.get("content_created_at"),
                            modified_time=e.get("content_modified_at"),
                            sha1_hash=e.get("sha1"),
                            etag=e.get("etag"),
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
                total_count = int(payload.get("total_count", 0))
                if entries and offset + len(entries) < total_count:
                    cur["offset"] = offset + len(entries)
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
        resp = await self._request("GET", f"{BOX_API_BASE}/files/{record.source_id}?fields=id,size")
        if resp.status_code == 404:
            raise SourceNotFoundError(f"Box file not found: {record.source_id}")
        if resp.status_code >= 400:
            raise ProviderError(f"Box file metadata failed ({resp.status_code})")
        return DownloadHandle(
            source_id=record.source_id,
            total_size=int(resp.json().get("size", record.size)),
            download_url=f"{BOX_API_BASE}/files/{record.source_id}/content",
        )

    async def read_range(self, handle: DownloadHandle, start: int, end: int) -> bytes:
        expected_len = end - start + 1
        assert handle.download_url is not None
        resp = await self._request("GET", handle.download_url, headers={"Range": f"bytes={start}-{end}"})
        if resp.status_code == 404:
            raise SourceNotFoundError(f"Box file vanished: {handle.source_id}")
        if resp.status_code in (200, 206):
            data = resp.content
            if resp.status_code == 200 and len(data) > expected_len:
                data = data[start : end + 1]
            if len(data) != expected_len:
                raise ProviderError(f"Box short read at {start}-{end}: expected {expected_len}, got {len(data)}")
            return data
        raise ProviderError(f"Box download failed ({resp.status_code}): {resp.text[:300]}")

    # --- Destination: Folders + Small Multipart & Large Chunked Upload Sessions ---

    async def ensure_root(self, root_path: str) -> str:
        clean = root_path.strip("/")
        if not clean:
            return "0"
        cached = self.state.get_meta(f"dest_root:box:{clean}")
        if cached:
            return cached
        parent_id = "0"
        acc = ""
        for seg in clean.split("/"):
            acc = f"{acc}/{seg}" if acc else seg
            parent_id = await self._find_or_create_folder(seg, parent_id, f"__root__/{acc}")
        self.state.set_meta(f"dest_root:box:{clean}", parent_id)
        return parent_id

    async def ensure_folder(self, rel_folder_path: str, dest_root_id: str) -> str:
        clean = rel_folder_path.strip("/")
        if not clean:
            return dest_root_id
        cached = self.state.get_folder_dest_id(clean)
        if cached:
            return cached
        parent_id = dest_root_id
        cur = ""
        for seg in clean.split("/"):
            cur = f"{cur}/{seg}" if cur else seg
            seg_cached = self.state.get_folder_dest_id(cur)
            if seg_cached:
                parent_id = seg_cached
                continue
            parent_id = await self._find_or_create_folder(seg, parent_id, cur)
            self.state.set_folder_dest_id(cur, parent_id)
        return parent_id

    async def _find_or_create_folder(self, name: str, parent_id: str, cache_key: str) -> str:
        lock = await self._get_folder_lock(cache_key)
        async with lock:
            if not cache_key.startswith("__root__/"):
                cached = self.state.get_folder_dest_id(cache_key)
                if cached:
                    return cached
            create = await self._request(
                "POST",
                f"{BOX_API_BASE}/folders",
                json={"name": name, "parent": {"id": parent_id}},
            )
            if create.status_code in (200, 201):
                return create.json()["id"]
            if create.status_code == 409:
                conflicts = (create.json().get("context_info") or {}).get("conflicts") or []
                if isinstance(conflicts, list) and conflicts:
                    return conflicts[0]["id"]
                if isinstance(conflicts, dict) and "id" in conflicts:
                    return conflicts["id"]
            raise ProviderError(f"Box folder create failed for '{name}' ({create.status_code}): {create.text[:300]}")

    async def find_existing(self, *, parent_id: str, rel_path: str, record: FileRecord) -> Optional[str]:
        offset = 0
        while True:
            resp = await self._request(
                "GET",
                f"{BOX_API_BASE}/folders/{parent_id}/items",
                params={"fields": "id,type,name,size,sha1", "limit": 1000, "offset": offset},
            )
            if resp.status_code >= 400:
                return None
            data = resp.json()
            entries = data.get("entries", [])
            for e in entries:
                if e.get("type") == "file" and e.get("name") == record.name and int(e.get("size", -1)) == record.size:
                    return e["id"]
            if not entries or offset + len(entries) >= int(data.get("total_count", 0)):
                return None
            offset += len(entries)

    async def _upload_small_file(self, parent_id: str, record: FileRecord, data: bytes) -> str:
        attrs: Dict[str, Any] = {"name": record.name, "parent": {"id": parent_id}}
        if record.created_time:
            attrs["content_created_at"] = record.created_time
        if record.modified_time:
            attrs["content_modified_at"] = record.modified_time
        resp = await self._request(
            "POST",
            f"{BOX_UPLOAD_BASE}/files/content",
            files={
                "attributes": (None, json.dumps(attrs), "application/json"),
                "file": (record.name, data, record.mime_type or "application/octet-stream"),
            },
        )
        if resp.status_code == 409:
            # File exists; upload new version
            conflicts = (resp.json().get("context_info") or {}).get("conflicts")
            existing_id = conflicts["id"] if isinstance(conflicts, dict) else conflicts[0]["id"]
            resp = await self._request(
                "POST",
                f"{BOX_UPLOAD_BASE}/files/{existing_id}/content",
                files={"file": (record.name, data, record.mime_type or "application/octet-stream")},
            )
        if resp.status_code >= 400:
            raise ProviderError(f"Box file upload failed ({resp.status_code}): {resp.text[:400]}")
        return resp.json()["entries"][0]["id"]

    async def upload_empty(self, *, parent_id: str, rel_path: str, record: FileRecord) -> str:
        return await self._upload_small_file(parent_id, record, b"")

    async def start_upload(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
        total_size: int,
    ) -> UploadSession:
        if total_size < BOX_CHUNKED_THRESHOLD:
            # Small-file pseudo-session: engine will deliver single chunk (or we buffer only <20 MB)
            token = json.dumps(
                {
                    "mode": "small",
                    "parent_id": parent_id,
                    "name": record.name,
                    "mime_type": record.mime_type,
                    "created_time": record.created_time,
                    "modified_time": record.modified_time,
                }
            )
            return UploadSession(session_token=token, next_offset=0)

        resp = await self._request(
            "POST",
            f"{BOX_UPLOAD_BASE}/files/upload_sessions",
            json={"folder_id": parent_id, "file_size": total_size, "file_name": record.name},
        )
        if resp.status_code >= 400:
            raise ProviderError(f"Box create upload session failed ({resp.status_code}): {resp.text[:400]}")
        sess = resp.json()
        token = json.dumps(
            {
                "mode": "chunked",
                "session_id": sess["id"],
                "part_size": int(sess["part_size"]),
                "parts": [],
                "sha1_hex": record.sha1_hash,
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
        if info.get("mode") == "small":
            return UploadSession(session_token=session_token, next_offset=0)
        sid = info["session_id"]
        resp = await self._request("GET", f"{BOX_UPLOAD_BASE}/files/upload_sessions/{sid}/parts", params={"limit": 1000})
        if resp.status_code in (404, 410):
            return None
        if resp.status_code >= 400:
            raise ProviderError(f"Box list parts failed ({resp.status_code}): {resp.text[:300]}")
        parts = resp.json().get("entries", [])
        parts.sort(key=lambda p: int(p["offset"]))
        next_off = 0
        contiguous = []
        for p in parts:
            if int(p["offset"]) == next_off:
                contiguous.append(p)
                next_off += int(p["size"])
        info["parts"] = contiguous
        return UploadSession(session_token=json.dumps(info), next_offset=next_off)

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
        if info.get("mode") == "small":
            # Accumulate small (<20 MB) file cleanly if chunk_size < total_size
            buf_key = f"_small_buf:{info['parent_id']}:{info['name']}"
            buf = getattr(self, "_small_buffers", None)
            if buf is None:
                buf = {}
                self._small_buffers = buf
            arr = buf.setdefault(buf_key, bytearray())
            if start == 0:
                arr.clear()
            arr.extend(chunk)
            if not is_final:
                return ChunkResult(completed=False, next_offset=start + len(chunk))
            data = bytes(arr)
            buf.pop(buf_key, None)
            dummy_rec = FileRecord(
                source_id="",
                path=info["name"],
                parent_path="",
                name=info["name"],
                size=total_size,
                mime_type=info.get("mime_type"),
                created_time=info.get("created_time"),
                modified_time=info.get("modified_time"),
                sha1_hash=None,
                sha256_hash=None,
                quickxor_hash=None,
                etag=None,
                status="in_progress",
                dest_id=None,
                upload_session=None,
                bytes_uploaded=0,
                retry_count=0,
                next_retry_at=0.0,
                last_error=None,
                started_at=None,
                completed_at=None,
                updated_at=0.0,
            )
            fid = await self._upload_small_file(info["parent_id"], dummy_rec, data)
            return ChunkResult(completed=True, next_offset=total_size, dest_file_id=fid)

        sid = info["session_id"]
        end = start + len(chunk) - 1
        part_sha1 = base64.b64encode(hashlib.sha1(chunk).digest()).decode("ascii")
        resp = await self._request(
            "PUT",
            f"{BOX_UPLOAD_BASE}/files/upload_sessions/{sid}",
            headers={
                "Digest": f"sha={part_sha1}",
                "Content-Range": f"bytes {start}-{end}/{total_size}",
                "Content-Type": "application/octet-stream",
            },
            content=chunk,
        )
        if resp.status_code in (404, 410):
            raise UploadSessionExpiredError("Box upload session expired")
        if resp.status_code >= 400:
            raise ProviderError(f"Box upload part failed ({resp.status_code}): {resp.text[:400]}")

        part = resp.json()["part"]
        parts: List[Dict[str, Any]] = info.get("parts", [])
        parts.append(part)
        info["parts"] = parts
        new_token = json.dumps(info)

        if not is_final:
            return ChunkResult(completed=False, next_offset=end + 1, updated_session_token=new_token)

        # Commit chunked session
        # Box requires overall file SHA-1 digest; if source provided sha1_hash use it, else fallback to combined hash
        if info.get("sha1_hex"):
            overall_digest = base64.b64encode(bytes.fromhex(info["sha1_hex"])).decode("ascii")
        else:
            overall_digest = base64.b64encode(hashlib.sha1(b"".join(p["sha1"].encode() for p in parts)).digest()).decode("ascii")

        commit_resp = await self._request(
            "POST",
            f"{BOX_UPLOAD_BASE}/files/upload_sessions/{sid}/commit",
            headers={"Digest": f"sha={overall_digest}"},
            json={"parts": parts},
        )
        if commit_resp.status_code >= 400:
            raise ProviderError(f"Box commit failed ({commit_resp.status_code}): {commit_resp.text[:400]}")
        entries = commit_resp.json().get("entries", [])
        fid = entries[0]["id"] if entries else sid
        return ChunkResult(completed=True, next_offset=total_size, dest_file_id=fid, updated_session_token=new_token)
