"""WebDAV provider (Nextcloud, ownCloud, Koofr, pCloud WebDAV, Synology NAS, Hetzner Storage Box)."""

from __future__ import annotations

import asyncio
import email.utils
import json
import random
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

import httpx

from ..state import FileRecord, StateStore
from .base import (
    DownloadHandle,
    ProviderError,
    QuotaExceededError,
    ScanStats,
    SourceNotFoundError,
    StorageProvider,
    join_rel_path,
    matches_skip_patterns,
)

PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8" ?>'
    b'<D:propfind xmlns:D="DAV:">'
    b"<D:prop><D:resourcetype/><D:getcontentlength/><D:getlastmodified/><D:getetag/><D:getcontenttype/></D:prop>"
    b"</D:propfind>"
)


_MULTISTATUS_END_RE = re.compile(r"</(?:[A-Za-z0-9_-]+:)?multistatus\s*>", re.IGNORECASE)


def _parse_multistatus_xml(raw_text: str) -> tuple[ET.Element, Optional[str]]:
    """Parse WebDAV multistatus XML, tolerating trailing server errors (e.g. locked OneDrive Personal Vault).

    Go's x/net/webdav (used by rclone serve webdav) writes HTTP 207 + </D:multistatus> before
    calling Readdir(); if a folder like OneDrive's Personal Vault returns an error, it appends
    plain text like 'Internal Server Error' right after </D:multistatus>.
    """
    text = raw_text.lstrip("\ufeff \t\r\n")
    trailing_err: Optional[str] = None
    m = _MULTISTATUS_END_RE.search(text)
    if m:
        after = text[m.end() :].strip()
        if after:
            trailing_err = after[:200]
            text = text[: m.end()]
    root = ET.fromstring(text)
    return root, trailing_err


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _parse_http_date_iso(val: str) -> Optional[str]:
    if not val:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(val)
        return dt.isoformat().replace("+00:00", "Z")
    except Exception:
        return None


class WebDAVProvider(StorageProvider):
    """WebDAV provider — works with Nextcloud, ownCloud, Koofr, pCloud, Synology NAS, Hetzner Storage Box."""

    provider_type = "webdav"
    display_name = "WebDAV (Nextcloud / ownCloud / NAS)"
    auth_mode = "credentials"
    description = "Any WebDAV host (Nextcloud, ownCloud, Koofr, pCloud, Synology, Hetzner) — zero-disk streaming"

    chunk_alignment = 1024 * 1024
    min_chunk_size = 1024 * 1024
    max_chunk_size = 16 * 1024 * 1024
    supports_resumable_chunks = False  # Standard WebDAV uses single streaming PUT (still zero-disk via async iterator!)

    def __init__(
        self,
        provider_cfg: Dict[str, Any],
        state: StateStore,
        http_client: Optional[httpx.AsyncClient] = None,
        max_http_retries: int = 5,
    ) -> None:
        self.state = state
        self.base_url = str(provider_cfg.get("base_url", "")).strip().rstrip("/")
        self.username = str(provider_cfg.get("username", "")).strip()
        self.password = str(provider_cfg.get("password", ""))
        self._auth = (self.username, self.password) if self.username else None
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            auth=self._auth,
            timeout=httpx.Timeout(connect=30.0, read=180.0, write=180.0, pool=30.0),
            follow_redirects=True,
        )
        self.max_http_retries = max_http_retries
        self._folder_locks: Dict[str, asyncio.Lock] = {}
        self._folder_locks_guard = asyncio.Lock()

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _validate(self) -> None:
        if not self.base_url:
            raise ProviderError("WebDAV provider requires 'base_url' in config.yaml.")

    def _build_url(self, rel_path: str) -> str:
        self._validate()
        clean = rel_path.strip("/")
        if not clean:
            return self.base_url + "/"
        encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in clean.split("/"))
        return f"{self.base_url}/{encoded}"

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        base_headers = dict(kwargs.pop("headers", {}) or {})
        for attempt in range(self.max_http_retries + 1):
            try:
                resp = await self._client.request(method, url, headers=dict(base_headers), **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"WebDAV network error: {exc}") from exc
                await asyncio.sleep(min(60.0, (2 ** attempt) + random.uniform(0.2, 1.0)))
                continue

            if resp.status_code == 507:
                raise QuotaExceededError("WebDAV storage quota exceeded (507 Insufficient Storage)")
            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"WebDAV error {resp.status_code}: {resp.text[:300]}")
                await asyncio.sleep(min(60.0, (2 ** attempt) + random.uniform(0.2, 1.0)))
                continue
            return resp
        raise ProviderError(f"WebDAV request exhausted retries: {url}")

    async def check_connection(self) -> Dict[str, Any]:
        resp = await self._request("PROPFIND", self._build_url(""), headers={"Depth": "0"}, content=PROPFIND_BODY)
        if resp.status_code not in (200, 207):
            raise ProviderError(f"WebDAV connection check failed ({resp.status_code}): {resp.text[:300]}")
        return {
            "provider": self.display_name,
            "account": f"{self.username}@{self.base_url}" if self.username else self.base_url,
            "used_bytes": 0,
            "total_bytes": None,
        }

    # --- Source: Recursive Checkpointed PROPFIND Scan & Range GET ---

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
        cursor_key = "scan_cursor:webdav:queue"
        if full_rescan:
            state.delete_meta(cursor_key)

        base_prefix_path = urllib.parse.urlsplit(self.base_url).path.rstrip("/")
        sub = subpath.strip("/")

        saved = state.get_meta(cursor_key)
        queue: List[str] = json.loads(saved) if saved else [""]

        state.set_meta("scan_in_progress", "1")
        try:
            while queue:
                if should_stop and should_stop():
                    break
                cur_rel = queue[0]
                target_path = join_rel_path(sub, cur_rel)
                target_url = self._build_url(target_path)
                try:
                    resp = await self._request(
                        "PROPFIND",
                        target_url,
                        headers={"Depth": "1", "Content-Type": "application/xml"},
                        content=PROPFIND_BODY,
                    )
                except ProviderError as exc:
                    if not cur_rel:
                        raise
                    state.add_event("WARN", f"Skipped inaccessible folder '{target_path}': {exc}")
                    queue.pop(0)
                    state.set_meta(cursor_key, json.dumps(queue)) if queue else state.delete_meta(cursor_key)
                    continue

                if resp.status_code == 404:
                    if not cur_rel:
                        raise SourceNotFoundError(f"WebDAV path not found: {target_path or '/'}")
                    state.add_event("WARN", f"Skipped missing subfolder '{target_path}' (404)")
                    queue.pop(0)
                    state.set_meta(cursor_key, json.dumps(queue)) if queue else state.delete_meta(cursor_key)
                    continue
                if resp.status_code in (401, 403):
                    if not cur_rel:
                        raise ProviderError(f"Access denied on root folder ({resp.status_code}): {resp.text[:300]}")
                    state.add_event("WARN", f"Skipped locked/forbidden folder '{target_path}' ({resp.status_code})")
                    queue.pop(0)
                    state.set_meta(cursor_key, json.dumps(queue)) if queue else state.delete_meta(cursor_key)
                    continue
                if resp.status_code not in (200, 207):
                    if not cur_rel:
                        raise ProviderError(f"WebDAV PROPFIND failed ({resp.status_code}): {resp.text[:300]}")
                    state.add_event("WARN", f"Skipped unreadable folder '{target_path}' (HTTP {resp.status_code})")
                    queue.pop(0)
                    state.set_meta(cursor_key, json.dumps(queue)) if queue else state.delete_meta(cursor_key)
                    continue

                try:
                    root, trailing_err = _parse_multistatus_xml(resp.text)
                except ET.ParseError as exc:
                    if not cur_rel:
                        raise ProviderError(f"Invalid WebDAV XML on root folder: {exc}") from exc
                    state.add_event("WARN", f"Skipped unreadable folder '{target_path}' (malformed response: {exc})")
                    queue.pop(0)
                    state.set_meta(cursor_key, json.dumps(queue)) if queue else state.delete_meta(cursor_key)
                    continue

                if trailing_err:
                    state.add_event(
                        "WARN",
                        f"Skipped locked/protected folder '{target_path}' ({trailing_err} — e.g. OneDrive Personal Vault).",
                    )
                for response_el in root:
                    if _strip_ns(response_el.tag) != "response":
                        continue
                    href = ""
                    is_col = False
                    size = 0
                    modified = None
                    etag = None
                    mime = None

                    for child in response_el:
                        ctag = _strip_ns(child.tag)
                        if ctag == "href":
                            href = urllib.parse.unquote(urllib.parse.urlsplit(child.text or "").path)
                        elif ctag == "propstat":
                            for ps in child:
                                if _strip_ns(ps.tag) == "prop":
                                    for prop in ps:
                                        ptag = _strip_ns(prop.tag)
                                        if ptag == "resourcetype":
                                            for rt in prop:
                                                if _strip_ns(rt.tag) == "collection":
                                                    is_col = True
                                        elif ptag == "getcontentlength" and prop.text:
                                            size = int(prop.text.strip())
                                        elif ptag == "getlastmodified" and prop.text:
                                            modified = _parse_http_date_iso(prop.text.strip())
                                        elif ptag == "getetag" and prop.text:
                                            etag = prop.text.strip().strip('"')
                                        elif ptag == "getcontenttype" and prop.text:
                                            mime = prop.text.strip()

                    # Convert full href path into path relative to base_url + subpath
                    rel_from_base = href
                    if base_prefix_path and rel_from_base.startswith(base_prefix_path):
                        rel_from_base = rel_from_base[len(base_prefix_path) :]
                    rel_from_base = rel_from_base.strip("/")

                    # Skip self entry of the current directory
                    if rel_from_base == target_path.strip("/"):
                        continue

                    rel_path = rel_from_base[len(sub) + 1 :] if sub and rel_from_base.startswith(sub + "/") else rel_from_base
                    if not rel_path:
                        continue
                    parent_path = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
                    name = rel_path.rsplit("/", 1)[-1]

                    if is_col:
                        state.upsert_folder(source_id=rel_from_base, path=rel_path, name=name)
                        queue.append(rel_path)
                        stats.folders_seen += 1
                    else:
                        matched = matches_skip_patterns(name, rel_path, patterns)
                        status = "skipped" if matched else "pending"
                        reason = f"Matched skip pattern '{matched}'" if matched else None
                        outcome = state.upsert_discovered_file(
                            source_id=rel_from_base,
                            path=rel_path,
                            parent_path=parent_path,
                            name=name,
                            size=size,
                            mime_type=mime,
                            modified_time=modified,
                            etag=etag,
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

    async def open_download(self, record: FileRecord) -> DownloadHandle:
        url = self._build_url(record.source_id)
        resp = await self._request("HEAD", url)
        if resp.status_code == 404:
            raise SourceNotFoundError(f"WebDAV file not found: {record.source_id}")
        size = int(resp.headers.get("Content-Length", record.size))
        return DownloadHandle(source_id=record.source_id, total_size=size, download_url=url)

    async def read_range(self, handle: DownloadHandle, start: int, end: int) -> bytes:
        expected_len = end - start + 1
        assert handle.download_url is not None
        resp = await self._request("GET", handle.download_url, headers={"Range": f"bytes={start}-{end}"})
        if resp.status_code == 404:
            raise SourceNotFoundError(f"WebDAV file vanished: {handle.source_id}")
        if resp.status_code in (200, 206):
            data = resp.content
            if resp.status_code == 200 and len(data) > expected_len:
                data = data[start : end + 1]
            if len(data) != expected_len:
                raise ProviderError(f"WebDAV short read at {start}-{end}: expected {expected_len}, got {len(data)}")
            return data
        raise ProviderError(f"WebDAV range GET failed ({resp.status_code})")

    # --- Destination: MKCOL + Zero-Disk Streaming PUT ---

    async def _mkcol_chain(self, rel_path: str) -> None:
        clean = rel_path.strip("/")
        if not clean:
            return
        acc = ""
        for seg in clean.split("/"):
            acc = f"{acc}/{seg}" if acc else seg
            async with self._folder_locks_guard:
                lock = self._folder_locks.setdefault(acc, asyncio.Lock())
            async with lock:
                if self.state.get_folder_dest_id(f"__dav__/{acc}"):
                    continue
                resp = await self._request("MKCOL", self._build_url(acc))
                # 201 Created, 405 Method Not Allowed (already exists), 301/409
                if resp.status_code in (200, 201, 204, 405):
                    self.state.set_folder_dest_id(f"__dav__/{acc}", acc)
                else:
                    raise ProviderError(f"WebDAV MKCOL failed for '{acc}' ({resp.status_code}): {resp.text[:200]}")

    async def ensure_root(self, root_path: str) -> str:
        clean = root_path.strip("/")
        if clean:
            await self._mkcol_chain(clean)
        return clean

    async def ensure_folder(self, rel_folder_path: str, dest_root_id: str) -> str:
        full = join_rel_path(dest_root_id, rel_folder_path)
        if full:
            await self._mkcol_chain(full)
        return full

    async def find_existing(self, *, parent_id: str, rel_path: str, record: FileRecord) -> Optional[str]:
        dest_rel = join_rel_path(parent_id, record.name)
        resp = await self._request("HEAD", self._build_url(dest_rel))
        if resp.status_code == 200 and int(resp.headers.get("Content-Length", -1)) == record.size:
            return dest_rel
        return None

    async def upload_empty(self, *, parent_id: str, rel_path: str, record: FileRecord) -> str:
        dest_rel = join_rel_path(parent_id, record.name)
        resp = await self._request("PUT", self._build_url(dest_rel), content=b"")
        if resp.status_code >= 400:
            raise ProviderError(f"WebDAV empty PUT failed ({resp.status_code}): {resp.text[:300]}")
        return dest_rel

    async def upload_stream(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
        total_size: int,
        chunks: AsyncIterator[bytes],
    ) -> str:
        dest_rel = join_rel_path(parent_id, record.name)
        resp = await self._client.put(
            self._build_url(dest_rel),
            headers={
                "Content-Length": str(total_size),
                "Content-Type": record.mime_type or "application/octet-stream",
            },
            content=chunks,
        )
        if resp.status_code == 507:
            raise QuotaExceededError("WebDAV storage quota exceeded")
        if resp.status_code >= 400:
            raise ProviderError(f"WebDAV streaming PUT failed ({resp.status_code}): {resp.text[:300]}")
        return dest_rel
