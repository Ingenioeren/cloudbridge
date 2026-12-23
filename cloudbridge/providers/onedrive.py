"""Microsoft OneDrive provider (Microsoft Graph API v1.0) — both Source & Destination."""

from __future__ import annotations

import asyncio
import random
import time
import urllib.parse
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

GRAPH_BASE = "https://graph.microsoft.com/v1.0"


def _normalize_graph_parent_path(raw_parent_path: str, source_subpath: str) -> str:
    if not raw_parent_path:
        return ""
    unquoted = urllib.parse.unquote(raw_parent_path)
    marker = "root:"
    idx = unquoted.find(marker)
    rel = unquoted[idx + len(marker) :].strip("/") if idx != -1 else unquoted.strip("/")

    sub = source_subpath.strip("/")
    if sub:
        if rel == sub:
            return ""
        prefix = sub + "/"
        if rel.startswith(prefix):
            return rel[len(prefix) :]
    return rel


class OneDriveProvider(StorageProvider):
    """Microsoft OneDrive (Personal & Work/School) via Microsoft Graph API v1.0."""

    provider_type = "onedrive"
    display_name = "Microsoft OneDrive"
    auth_mode = "oauth_device"
    description = "Personal OneDrive & OneDrive for Business (Microsoft Graph /delta + 320 KiB resumable chunks)"

    chunk_alignment = 320 * 1024  # 320 KiB required by Graph upload sessions
    min_chunk_size = 320 * 1024
    max_chunk_size = 60 * 1024 * 1024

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

    async def _graph_request(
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
                token = await self.auth.get_token("onedrive", force_refresh=force_refresh)
                force_refresh = False
                headers["Authorization"] = f"Bearer {token}"

            try:
                resp = await self._client.request(method, url, headers=headers, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"Network error calling OneDrive: {exc}") from exc
                await asyncio.sleep(min(60.0, (2 ** attempt) + random.uniform(0.2, 1.0)))
                continue

            if resp.status_code == 401 and include_auth and attempt < self.max_http_retries:
                force_refresh = True
                continue

            if resp.status_code == 507:
                raise QuotaExceededError(f"OneDrive storage quota exceeded: {resp.text[:300]}")

            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"OneDrive API error {resp.status_code}: {resp.text[:400]}")
                retry_after = resp.headers.get("Retry-After")
                delay = (
                    float(retry_after) + random.uniform(0.2, 1.0)
                    if retry_after and retry_after.isdigit()
                    else min(60.0, (2 ** attempt) + random.uniform(0.2, 1.0))
                )
                await asyncio.sleep(delay)
                continue

            return resp

        raise ProviderError(f"OneDrive request exhausted retries: {url}")

    async def check_connection(self) -> Dict[str, Any]:
        resp = await self._graph_request("GET", f"{GRAPH_BASE}/me/drive?$select=id,driveType,owner,quota")
        if resp.status_code >= 400:
            raise ProviderError(f"OneDrive connection check failed ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        quota = data.get("quota") or {}
        owner = ((data.get("owner") or {}).get("user") or {}).get("displayName", "OneDrive")
        return {
            "provider": self.display_name,
            "account": owner,
            "used_bytes": int(quota.get("used", 0)),
            "total_bytes": int(quota.get("total", 0)) if quota.get("total") else None,
        }

    # --- Source: Resumable /delta Scan & Byte-Range Streaming ---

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

        if full_rescan:
            state.delete_meta("scan_cursor:onedrive:next")
            state.delete_meta("scan_cursor:onedrive:delta")

        next_link = state.get_meta("scan_cursor:onedrive:next")
        delta_link = state.get_meta("scan_cursor:onedrive:delta")

        if next_link:
            url: Optional[str] = next_link
        elif delta_link:
            url = delta_link
        else:
            sub = subpath.strip("/")
            if sub:
                encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in sub.split("/"))
                url = f"{GRAPH_BASE}/me/drive/root:/{encoded}:/delta"
            else:
                url = f"{GRAPH_BASE}/me/drive/root/delta"

        state.set_meta("scan_in_progress", "1")
        try:
            while url:
                if should_stop and should_stop():
                    break
                resp = await self._graph_request("GET", url)
                if resp.status_code == 404:
                    raise SourceNotFoundError(f"OneDrive path not found: {subpath or '/'}")
                if resp.status_code >= 400:
                    raise ProviderError(f"OneDrive delta scan error ({resp.status_code}): {resp.text[:400]}")

                payload = resp.json()
                for item in payload.get("value", []):
                    self._process_delta_item(item, state, subpath, patterns, stats)

                stats.pages_fetched += 1
                next_url = payload.get("@odata.nextLink")
                new_delta = payload.get("@odata.deltaLink")

                if next_url:
                    state.set_meta("scan_cursor:onedrive:next", next_url)
                    url = next_url
                else:
                    state.delete_meta("scan_cursor:onedrive:next")
                    if new_delta:
                        state.set_meta("scan_cursor:onedrive:delta", new_delta)
                    url = None

                if on_page:
                    on_page(stats)

            if url is None:
                state.set_meta("last_scan_completed_at", str(time.time()))
        finally:
            state.set_meta("scan_in_progress", "0")
        return stats

    def _process_delta_item(
        self,
        item: Dict[str, Any],
        state: StateStore,
        subpath: str,
        patterns: List[str],
        stats: ScanStats,
    ) -> None:
        item_id = item.get("id")
        if not item_id or "root" in item:
            return
        if "deleted" in item:
            state.mark_deleted_on_source(item_id)
            stats.files_deleted += 1
            return

        name = item.get("name", "")
        parent_ref = item.get("parentReference") or {}
        parent_path = _normalize_graph_parent_path(parent_ref.get("path", ""), subpath)
        rel_path = f"{parent_path}/{name}" if parent_path else name

        sub = subpath.strip("/")
        if sub and "folder" in item and not parent_path and name == sub.rsplit("/", 1)[-1]:
            raw_p = urllib.parse.unquote(parent_ref.get("path", ""))
            expected_parent = sub.rsplit("/", 1)[0] if "/" in sub else ""
            marker = "root:"
            idx = raw_p.find(marker)
            raw_rel_parent = raw_p[idx + len(marker) :].strip("/") if idx != -1 else ""
            if raw_rel_parent == expected_parent:
                return

        if "package" in item:
            pkg_type = (item.get("package") or {}).get("type", "package")
            state.upsert_discovered_file(
                source_id=item_id,
                path=rel_path,
                parent_path=parent_path,
                name=name,
                size=int(item.get("size", 0)),
                created_time=item.get("createdDateTime"),
                modified_time=item.get("lastModifiedDateTime"),
                etag=item.get("eTag"),
                status="skipped",
                last_error=f"Unsupported OneDrive package ({pkg_type})",
            )
            stats.files_skipped += 1
            return

        if "folder" in item:
            state.upsert_folder(source_id=item_id, path=rel_path, name=name, parent_source_id=parent_ref.get("id"))
            stats.folders_seen += 1
            return

        if "file" not in item:
            return

        file_info = item.get("file") or {}
        hashes = file_info.get("hashes") or {}
        fs_info = item.get("fileSystemInfo") or {}

        matched = matches_skip_patterns(name, rel_path, patterns)
        status = "skipped" if matched else "pending"
        reason = f"Matched skip pattern '{matched}'" if matched else None

        outcome = state.upsert_discovered_file(
            source_id=item_id,
            path=rel_path,
            parent_path=parent_path,
            name=name,
            size=int(item.get("size", 0)),
            mime_type=file_info.get("mimeType"),
            created_time=fs_info.get("createdDateTime") or item.get("createdDateTime"),
            modified_time=fs_info.get("lastModifiedDateTime") or item.get("lastModifiedDateTime"),
            sha1_hash=hashes.get("sha1Hash"),
            sha256_hash=hashes.get("sha256Hash"),
            quickxor_hash=hashes.get("quickXorHash"),
            etag=item.get("eTag"),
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

    async def _fetch_download_url(self, item_id: str) -> tuple[str, int]:
        url = f"{GRAPH_BASE}/me/drive/items/{item_id}?$select=id,name,size,@microsoft.graph.downloadUrl"
        resp = await self._graph_request("GET", url)
        if resp.status_code == 404:
            raise SourceNotFoundError(f"OneDrive item not found: {item_id}")
        if resp.status_code >= 400:
            raise ProviderError(f"OneDrive item metadata error ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        size = int(data.get("size", 0))
        dl_url = data.get("@microsoft.graph.downloadUrl")
        if dl_url:
            return dl_url, size

        token = await self.auth.get_token("onedrive")
        r = await self._client.get(
            f"{GRAPH_BASE}/me/drive/items/{item_id}/content",
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
        )
        if r.status_code in (301, 302, 307, 308) and "location" in r.headers:
            return r.headers["location"], size
        raise ProviderError(f"Could not resolve OneDrive download URL for {item_id}")

    async def open_download(self, record: FileRecord) -> DownloadHandle:
        dl_url, size = await self._fetch_download_url(record.source_id)
        return DownloadHandle(source_id=record.source_id, total_size=size, download_url=dl_url)

    async def read_range(self, handle: DownloadHandle, start: int, end: int) -> bytes:
        expected_len = end - start + 1
        refreshed = False
        for attempt in range(self.max_http_retries + 1):
            assert handle.download_url is not None
            try:
                # Never send Authorization header to pre-authenticated Microsoft CDN download URLs
                resp = await self._client.get(handle.download_url, headers={"Range": f"bytes={start}-{end}"})
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"OneDrive range download error at {start}-{end}: {exc}") from exc
                await asyncio.sleep(min(30.0, (2 ** attempt) + random.uniform(0, 1)))
                continue

            if resp.status_code in (401, 403, 410) and not refreshed:
                handle.download_url, _ = await self._fetch_download_url(handle.source_id)
                refreshed = True
                continue

            if resp.status_code == 404:
                raise SourceNotFoundError(f"OneDrive item disappeared during download: {handle.source_id}")

            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"OneDrive download failed ({resp.status_code}) at byte {start}")
                ra = resp.headers.get("Retry-After")
                delay = float(ra) + 0.3 if ra and ra.isdigit() else min(60.0, (2 ** attempt) + random.uniform(0.2, 1))
                await asyncio.sleep(delay)
                continue

            if resp.status_code in (200, 206):
                data = resp.content
                if resp.status_code == 200 and len(data) > expected_len:
                    data = data[start : end + 1]
                if len(data) != expected_len:
                    if attempt >= self.max_http_retries:
                        raise ProviderError(f"OneDrive short read: expected {expected_len}, got {len(data)}")
                    await asyncio.sleep(1.0 + attempt)
                    continue
                return data

            raise ProviderError(f"Unexpected OneDrive CDN status {resp.status_code} at byte {start}")

        raise ProviderError(f"Exhausted retries reading OneDrive bytes {start}-{end}")

    # --- Destination: Folders & Graph Resumable Upload Sessions ---

    async def ensure_root(self, root_path: str) -> str:
        clean = root_path.strip("/")
        if not clean:
            return "root"
        cached = self.state.get_meta(f"dest_root:onedrive:{clean}")
        if cached:
            return cached
        parent_id = "root"
        acc = ""
        for seg in clean.split("/"):
            acc = f"{acc}/{seg}" if acc else seg
            parent_id = await self._find_or_create_folder(seg, parent_id, f"__root__/{acc}")
        self.state.set_meta(f"dest_root:onedrive:{clean}", parent_id)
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

            encoded = urllib.parse.quote(name, safe="")
            base = f"{GRAPH_BASE}/me/drive/root" if parent_id == "root" else f"{GRAPH_BASE}/me/drive/items/{parent_id}"
            check = await self._graph_request("GET", f"{base}:/{encoded}:?$select=id,folder")
            if check.status_code == 200 and "folder" in check.json():
                return check.json()["id"]

            children_url = f"{GRAPH_BASE}/me/drive/root/children" if parent_id == "root" else f"{GRAPH_BASE}/me/drive/items/{parent_id}/children"
            create = await self._graph_request(
                "POST",
                children_url,
                json={"name": name, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"},
            )
            if create.status_code in (200, 201):
                return create.json()["id"]
            if create.status_code == 409:
                # Created concurrently; fetch ID
                recheck = await self._graph_request("GET", f"{base}:/{encoded}:?$select=id")
                if recheck.status_code == 200:
                    return recheck.json()["id"]
            raise ProviderError(f"OneDrive folder creation failed for '{name}' ({create.status_code}): {create.text[:300]}")

    async def find_existing(self, *, parent_id: str, rel_path: str, record: FileRecord) -> Optional[str]:
        encoded = urllib.parse.quote(record.name, safe="")
        base = f"{GRAPH_BASE}/me/drive/root" if parent_id == "root" else f"{GRAPH_BASE}/me/drive/items/{parent_id}"
        resp = await self._graph_request("GET", f"{base}:/{encoded}:?$select=id,size,file")
        if resp.status_code == 200:
            item = resp.json()
            if "file" in item and int(item.get("size", -1)) == record.size:
                return item["id"]
        return None

    async def upload_empty(self, *, parent_id: str, rel_path: str, record: FileRecord) -> str:
        encoded = urllib.parse.quote(record.name, safe="")
        base = f"{GRAPH_BASE}/me/drive/root" if parent_id == "root" else f"{GRAPH_BASE}/me/drive/items/{parent_id}"
        resp = await self._graph_request(
            "PUT",
            f"{base}:/{encoded}:/content",
            headers={"Content-Type": record.mime_type or "application/octet-stream"},
            content=b"",
        )
        if resp.status_code >= 400:
            raise ProviderError(f"OneDrive empty file upload failed ({resp.status_code}): {resp.text[:300]}")
        return resp.json()["id"]

    async def start_upload(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
        total_size: int,
    ) -> UploadSession:
        encoded = urllib.parse.quote(record.name, safe="")
        base = f"{GRAPH_BASE}/me/drive/root" if parent_id == "root" else f"{GRAPH_BASE}/me/drive/items/{parent_id}"
        fs_info: Dict[str, Any] = {}
        if record.created_time:
            fs_info["createdDateTime"] = record.created_time
        if record.modified_time:
            fs_info["lastModifiedDateTime"] = record.modified_time
        body: Dict[str, Any] = {"item": {"@microsoft.graph.conflictBehavior": "replace"}}
        if fs_info:
            body["item"]["fileSystemInfo"] = fs_info

        resp = await self._graph_request("POST", f"{base}:/{encoded}:/createUploadSession", json=body)
        if resp.status_code >= 400:
            raise ProviderError(f"OneDrive createUploadSession failed ({resp.status_code}): {resp.text[:400]}")
        upload_url = resp.json().get("uploadUrl")
        if not upload_url:
            raise ProviderError("OneDrive createUploadSession returned no uploadUrl")
        return UploadSession(session_token=upload_url, next_offset=0)

    async def resume_upload(
        self,
        *,
        session_token: str,
        total_size: int,
        expected_offset: int,
    ) -> Optional[UploadSession]:
        resp = await self._graph_request("GET", session_token, include_auth=False)
        if resp.status_code in (404, 410):
            return None
        if resp.status_code >= 400:
            raise ProviderError(f"OneDrive upload session probe failed ({resp.status_code}): {resp.text[:300]}")
        ranges = resp.json().get("nextExpectedRanges") or []
        if not ranges:
            return UploadSession(session_token=session_token, next_offset=0)
        start_str = str(ranges[0]).split("-", 1)[0]
        next_offset = int(start_str) if start_str.isdigit() else 0
        return UploadSession(session_token=session_token, next_offset=next_offset)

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
        resp = await self._graph_request(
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
        if resp.status_code == 202:
            ranges = resp.json().get("nextExpectedRanges") or []
            next_off = end + 1
            if ranges:
                s = str(ranges[0]).split("-", 1)[0]
                if s.isdigit():
                    next_off = int(s)
            return ChunkResult(completed=False, next_offset=next_off)
        if resp.status_code in (404, 410):
            raise UploadSessionExpiredError(f"OneDrive upload session expired ({resp.status_code})")
        raise ProviderError(f"OneDrive chunk upload failed ({resp.status_code}): {resp.text[:400]}")
