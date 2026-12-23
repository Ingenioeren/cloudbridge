"""Native pCloud provider (Official HTTP/JSON API — US & EU data regions) — both Source & Destination."""

from __future__ import annotations

import asyncio
import datetime
import json
import random
import time
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

import httpx

from ..auth import OAuthManager
from ..state import FileRecord, StateStore
from .base import (
    DownloadHandle,
    ProviderError,
    QuotaExceededError,
    ScanStats,
    SourceNotFoundError,
    StorageProvider,
    matches_skip_patterns,
)


def _pcloud_api_base(region: str) -> str:
    return "https://eapi.pcloud.com" if str(region).lower().strip() == "eu" else "https://api.pcloud.com"


def _ts_from_iso(iso_str: Optional[str]) -> Optional[int]:
    if not iso_str:
        return None
    try:
        return int(datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


class PCloudProvider(StorageProvider):
    """pCloud (Official HTTP/JSON API — US & EU servers, Range streaming & zero-disk PUT upload)."""

    provider_type = "pcloud"
    display_name = "pCloud (US / EU)"
    auth_mode = "oauth_browser"
    description = "pCloud official API (US & EU data centers — recursive scan, Range download & streaming PUT)"

    chunk_alignment = 1024 * 1024
    min_chunk_size = 1024 * 1024
    max_chunk_size = 16 * 1024 * 1024
    supports_resumable_chunks = False  # Uses official streaming PUT /uploadfile (zero temp disk!)

    def __init__(
        self,
        provider_cfg: Dict[str, Any],
        auth: OAuthManager,
        state: StateStore,
        http_client: Optional[httpx.AsyncClient] = None,
        max_http_retries: int = 5,
    ) -> None:
        self.cfg = provider_cfg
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

    def _api_base(self) -> str:
        # Prefer token-detected region if saved during OAuth, else config region
        tok = self.auth.tokens.get("pcloud") or {}
        region = tok.get("region") or self.cfg.get("region") or "us"
        return _pcloud_api_base(region)

    async def _api_call(self, method: str, endpoint: str, **kwargs: Any) -> Dict[str, Any]:
        base_headers = dict(kwargs.pop("headers", {}) or {})
        url = f"{self._api_base()}/{endpoint.lstrip('/')}"

        for attempt in range(self.max_http_retries + 1):
            token = await self.auth.get_token("pcloud")
            headers = dict(base_headers)
            headers["Authorization"] = f"Bearer {token}"

            try:
                resp = await self._client.request(method, url, headers=headers, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"Network error calling pCloud {endpoint}: {exc}") from exc
                await asyncio.sleep(min(60.0, (2 ** attempt) + random.uniform(0.2, 1.0)))
                continue

            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"pCloud HTTP error {resp.status_code}: {resp.text[:300]}")
                await asyncio.sleep(min(60.0, (2 ** attempt) + random.uniform(0.3, 1.0)))
                continue

            if resp.status_code >= 400:
                raise ProviderError(f"pCloud error ({resp.status_code}): {resp.text[:300]}")

            data = resp.json()
            code = int(data.get("result", 0))
            if code == 0:
                return data
            if code in (2005, 2009):  # Directory / File not found
                raise SourceNotFoundError(f"pCloud item not found: {data.get('error', endpoint)}")
            if code in (2008, 2041):  # Over quota
                raise QuotaExceededError(f"pCloud storage quota exceeded: {data.get('error', '')}")
            raise ProviderError(f"pCloud API error {code}: {data.get('error', resp.text[:200])}")

        raise ProviderError(f"pCloud request exhausted retries: {endpoint}")

    async def check_connection(self) -> Dict[str, Any]:
        info = await self._api_call("GET", "userinfo")
        return {
            "provider": self.display_name,
            "account": info.get("email", "pCloud"),
            "used_bytes": int(info.get("usedquota", 0)),
            "total_bytes": int(info["quota"]) if info.get("quota") else None,
        }

    # --- Source: Checkpointed Folder Queue Scan + Range Download ---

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
        cursor_key = "scan_cursor:pcloud:queue"
        if full_rescan:
            state.delete_meta(cursor_key)

        saved = state.get_meta(cursor_key)
        if saved:
            queue: List[Dict[str, Any]] = json.loads(saved)
        else:
            sub = subpath.strip("/")
            if sub:
                meta = await self._api_call("GET", "listfolder", params={"path": f"/{sub}", "nofiles": 1})
                root_id = str(meta["metadata"]["folderid"])
            else:
                root_id = "0"
            queue = [{"folder_id": root_id, "rel_path": ""}]

        state.set_meta("scan_in_progress", "1")
        try:
            while queue:
                if should_stop and should_stop():
                    break
                cur = queue[0]
                fid = cur["folder_id"]
                rel_folder = cur["rel_path"]

                data = await self._api_call("GET", "listfolder", params={"folderid": fid})
                contents = (data.get("metadata") or {}).get("contents") or []

                for entry in contents:
                    name = entry.get("name", "")
                    rel_path = f"{rel_folder}/{name}" if rel_folder else name
                    if entry.get("isfolder"):
                        sub_fid = str(entry["folderid"])
                        state.upsert_folder(source_id=sub_fid, path=rel_path, name=name, parent_source_id=fid)
                        queue.append({"folder_id": sub_fid, "rel_path": rel_path})
                        stats.folders_seen += 1
                    else:
                        file_id = str(entry["fileid"])
                        matched = matches_skip_patterns(name, rel_path, patterns)
                        status = "skipped" if matched else "pending"
                        reason = f"Matched skip pattern '{matched}'" if matched else None
                        outcome = state.upsert_discovered_file(
                            source_id=file_id,
                            path=rel_path,
                            parent_path=rel_folder,
                            name=name,
                            size=int(entry.get("size", 0)),
                            mime_type=entry.get("contenttype"),
                            created_time=entry.get("created"),
                            modified_time=entry.get("modified"),
                            etag=str(entry.get("hash", "")),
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

                queue.pop(0)
                stats.pages_fetched += 1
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

    async def _get_file_download_url(self, file_id: str) -> tuple[str, int]:
        data = await self._api_call("GET", "getfilelink", params={"fileid": file_id})
        hosts = data.get("hosts") or []
        path = data.get("path") or ""
        if not hosts or not path:
            raise ProviderError(f"pCloud getfilelink returned no hosts/path for file {file_id}")
        url = f"https://{hosts[0]}{path}"
        return url, int(data.get("size", 0))

    async def open_download(self, record: FileRecord) -> DownloadHandle:
        url, size = await self._get_file_download_url(record.source_id)
        return DownloadHandle(source_id=record.source_id, total_size=size or record.size, download_url=url)

    async def read_range(self, handle: DownloadHandle, start: int, end: int) -> bytes:
        expected_len = end - start + 1
        refreshed = False
        for attempt in range(self.max_http_retries + 1):
            assert handle.download_url is not None
            try:
                resp = await self._client.get(handle.download_url, headers={"Range": f"bytes={start}-{end}"})
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"pCloud download network error: {exc}") from exc
                await asyncio.sleep(min(30.0, (2 ** attempt) + 0.5))
                continue

            if resp.status_code in (401, 403, 410) and not refreshed:
                handle.download_url, _ = await self._get_file_download_url(handle.source_id)
                refreshed = True
                continue
            if resp.status_code == 404:
                raise SourceNotFoundError(f"pCloud file disappeared: {handle.source_id}")
            if resp.status_code in (200, 206):
                data = resp.content
                if resp.status_code == 200 and len(data) > expected_len:
                    data = data[start : end + 1]
                if len(data) != expected_len:
                    raise ProviderError(f"pCloud short read at {start}-{end}: expected {expected_len}, got {len(data)}")
                return data
            raise ProviderError(f"pCloud range download failed ({resp.status_code})")
        raise ProviderError(f"pCloud download exhausted retries at bytes {start}-{end}")

    # --- Destination: Folder Creation & Zero-Disk Streaming PUT ---

    async def _ensure_folder_segment(self, name: str, parent_id: str, cache_key: str) -> str:
        async with self._folder_locks_guard:
            lock = self._folder_locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            if not cache_key.startswith("__root__/"):
                cached = self.state.get_folder_dest_id(cache_key)
                if cached:
                    return cached
            data = await self._api_call(
                "GET",
                "createfolderifnotexists",
                params={"folderid": parent_id, "name": name},
            )
            return str(data["metadata"]["folderid"])

    async def ensure_root(self, root_path: str) -> str:
        clean = root_path.strip("/")
        if not clean:
            return "0"
        cached = self.state.get_meta(f"dest_root:pcloud:{clean}")
        if cached:
            return cached
        parent_id = "0"
        acc = ""
        for seg in clean.split("/"):
            acc = f"{acc}/{seg}" if acc else seg
            parent_id = await self._ensure_folder_segment(seg, parent_id, f"__root__/{acc}")
        self.state.set_meta(f"dest_root:pcloud:{clean}", parent_id)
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
            parent_id = await self._ensure_folder_segment(seg, parent_id, cur)
            self.state.set_folder_dest_id(cur, parent_id)
        return parent_id

    async def find_existing(self, *, parent_id: str, rel_path: str, record: FileRecord) -> Optional[str]:
        try:
            data = await self._api_call("GET", "listfolder", params={"folderid": parent_id})
        except ProviderError:
            return None
        for entry in (data.get("metadata") or {}).get("contents") or []:
            if not entry.get("isfolder") and entry.get("name") == record.name and int(entry.get("size", -1)) == record.size:
                return str(entry["fileid"])
        return None

    async def upload_empty(self, *, parent_id: str, rel_path: str, record: FileRecord) -> str:
        params: Dict[str, Any] = {"folderid": parent_id, "filename": record.name, "nopartial": 1}
        mtime = _ts_from_iso(record.modified_time)
        if mtime:
            params["mtime"] = mtime
        data = await self._api_call("PUT", "uploadfile", params=params, content=b"")
        return str(data["metadata"][0]["fileid"])

    async def upload_stream(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
        total_size: int,
        chunks: AsyncIterator[bytes],
    ) -> str:
        params: Dict[str, Any] = {"folderid": parent_id, "filename": record.name, "nopartial": 1}
        mtime = _ts_from_iso(record.modified_time)
        if mtime:
            params["mtime"] = mtime
        token = await self.auth.get_token("pcloud")
        resp = await self._client.put(
            f"{self._api_base()}/uploadfile",
            params=params,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Length": str(total_size),
                "Content-Type": record.mime_type or "application/octet-stream",
            },
            content=chunks,
        )
        if resp.status_code >= 400:
            raise ProviderError(f"pCloud streaming upload failed ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        code = int(data.get("result", 0))
        if code in (2008, 2041):
            raise QuotaExceededError("pCloud storage quota exceeded")
        if code != 0:
            raise ProviderError(f"pCloud upload error {code}: {data.get('error', '')}")
        return str(data["metadata"][0]["fileid"])
