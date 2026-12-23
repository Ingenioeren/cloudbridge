"""S3-compatible provider (AWS S3, Backblaze B2, Cloudflare R2, Wasabi, DigitalOcean Spaces, MinIO)."""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import hmac
import json
import random
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from ..state import FileRecord, StateStore
from .base import (
    ChunkResult,
    DownloadHandle,
    ProviderError,
    ScanStats,
    SourceNotFoundError,
    StorageProvider,
    UploadSession,
    UploadSessionExpiredError,
    join_rel_path,
    matches_skip_patterns,
)


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_headers(
    *,
    method: str,
    url: str,
    region: str,
    access_key: str,
    secret_key: str,
    payload: bytes = b"",
    extra_headers: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Sign an S3 HTTP request using pure-stdlib AWS Signature Version 4."""
    parsed = urllib.parse.urlsplit(url)
    host = parsed.netloc
    canonical_uri = urllib.parse.quote(urllib.parse.unquote(parsed.path or "/"), safe="/~-._")

    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    query_pairs.sort(key=lambda kv: (kv[0], kv[1]))
    canonical_query = "&".join(
        f"{urllib.parse.quote(k, safe='~-._')}={urllib.parse.quote(v, safe='~-._')}" for k, v in query_pairs
    )

    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(payload).hexdigest()

    headers: Dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if extra_headers:
        for k, v in extra_headers.items():
            headers[k.lower()] = v.strip()

    signed_keys = sorted(headers.keys())
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in signed_keys)
    signed_headers = ";".join(signed_keys)

    canonical_request = "\n".join(
        [method.upper(), canonical_uri, canonical_query, canonical_headers, signed_headers, payload_hash]
    )
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, "s3")
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    # Remove explicit host header so httpx sets it cleanly without duplicates
    out = {k: v for k, v in headers.items() if k != "host"}
    return out


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


class S3Provider(StorageProvider):
    """S3-Compatible Object Storage (AWS S3, Backblaze B2, Cloudflare R2, Wasabi, MinIO, DigitalOcean Spaces)."""

    provider_type = "s3"
    display_name = "S3-Compatible Storage"
    auth_mode = "credentials"
    description = "AWS S3, Backblaze B2, Cloudflare R2, Wasabi, MinIO (SigV4 + 5 MiB Multipart Resumable)"

    chunk_alignment = 1024 * 1024
    min_chunk_size = 5 * 1024 * 1024  # S3 requires >= 5 MiB for all non-final multipart parts
    max_chunk_size = 64 * 1024 * 1024

    def __init__(
        self,
        provider_cfg: Dict[str, Any],
        state: StateStore,
        http_client: Optional[httpx.AsyncClient] = None,
        max_http_retries: int = 5,
    ) -> None:
        self.cfg = provider_cfg
        self.state = state
        self.bucket = str(provider_cfg.get("bucket", "")).strip()
        self.region = str(provider_cfg.get("region", "us-east-1")).strip() or "us-east-1"
        self.access_key = str(provider_cfg.get("access_key_id", "")).strip()
        self.secret_key = str(provider_cfg.get("secret_access_key", "")).strip()
        endpoint = str(provider_cfg.get("endpoint_url", "")).strip().rstrip("/")
        self.endpoint_url = endpoint or f"https://s3.{self.region}.amazonaws.com"

        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=30.0, read=180.0, write=180.0, pool=30.0),
            follow_redirects=True,
        )
        self.max_http_retries = max_http_retries

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _validate_cfg(self) -> None:
        if not self.bucket or not self.access_key or not self.secret_key:
            raise ProviderError(
                "S3 provider requires 'bucket', 'access_key_id', and 'secret_access_key' in config.yaml."
            )

    def _object_url(self, key: str = "", query: Optional[Dict[str, str]] = None) -> str:
        # Path-style URL works universally across AWS S3, R2, B2, Wasabi, and MinIO
        encoded_bucket = urllib.parse.quote(self.bucket, safe="")
        encoded_key = "/".join(urllib.parse.quote(seg, safe="-_.~") for seg in key.lstrip("/").split("/")) if key else ""
        base = f"{self.endpoint_url}/{encoded_bucket}"
        if encoded_key:
            base = f"{base}/{encoded_key}"
        if query:
            qs = urllib.parse.urlencode(sorted(query.items()))
            return f"{base}?{qs}"
        return base

    async def _request(
        self,
        method: str,
        key: str = "",
        *,
        query: Optional[Dict[str, str]] = None,
        payload: bytes = b"",
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> httpx.Response:
        self._validate_cfg()
        url = self._object_url(key, query)

        for attempt in range(self.max_http_retries + 1):
            headers = _sigv4_headers(
                method=method,
                url=url,
                region=self.region,
                access_key=self.access_key,
                secret_key=self.secret_key,
                payload=payload,
                extra_headers=extra_headers,
            )
            try:
                resp = await self._client.request(method, url, headers=headers, content=payload if payload else None)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"Network error calling S3: {exc}") from exc
                await asyncio.sleep(min(60.0, (2 ** attempt) + random.uniform(0.2, 1.0)))
                continue

            if resp.status_code in (429, 500, 502, 503, 504):
                if attempt >= self.max_http_retries:
                    raise ProviderError(f"S3 error {resp.status_code}: {resp.text[:400]}")
                await asyncio.sleep(min(60.0, (2 ** attempt) + random.uniform(0.3, 1.2)))
                continue

            return resp

        raise ProviderError(f"S3 request exhausted retries: {url}")

    async def check_connection(self) -> Dict[str, Any]:
        resp = await self._request("HEAD")
        if resp.status_code >= 400:
            raise ProviderError(f"S3 bucket '{self.bucket}' check failed ({resp.status_code}): {resp.text[:300]}")
        return {
            "provider": self.display_name,
            "account": f"s3://{self.bucket} ({self.endpoint_url})",
            "used_bytes": 0,
            "total_bytes": None,
        }

    # --- Source: ListObjectsV2 Checkpointed Scan + Range GET ---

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
        cursor_key = "scan_cursor:s3:continuation"

        if full_rescan:
            state.delete_meta(cursor_key)

        prefix = subpath.strip("/")
        if prefix:
            prefix += "/"

        cont_token = state.get_meta(cursor_key)
        state.set_meta("scan_in_progress", "1")
        try:
            while True:
                if should_stop and should_stop():
                    break
                query: Dict[str, str] = {"list-type": "2", "max-keys": "1000"}
                if prefix:
                    query["prefix"] = prefix
                if cont_token:
                    query["continuation-token"] = cont_token

                resp = await self._request("GET", "", query=query)
                if resp.status_code >= 400:
                    raise ProviderError(f"S3 ListObjectsV2 failed ({resp.status_code}): {resp.text[:400]}")

                root = ET.fromstring(resp.text)
                is_truncated = False
                next_token: Optional[str] = None

                for elem in root:
                    tag = _strip_ns(elem.tag)
                    if tag == "IsTruncated":
                        is_truncated = (elem.text or "").lower() == "true"
                    elif tag == "NextContinuationToken":
                        next_token = elem.text
                    elif tag == "Contents":
                        fields = {_strip_ns(c.tag): (c.text or "") for c in elem}
                        full_key = fields.get("Key", "")
                        if not full_key or full_key.endswith("/"):
                            continue
                        rel_path = full_key[len(prefix) :] if prefix and full_key.startswith(prefix) else full_key
                        rel_path = rel_path.lstrip("/")
                        if not rel_path:
                            continue
                        parent_path = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
                        name = rel_path.rsplit("/", 1)[-1]
                        matched = matches_skip_patterns(name, rel_path, patterns)
                        status = "skipped" if matched else "pending"
                        reason = f"Matched skip pattern '{matched}'" if matched else None
                        outcome = state.upsert_discovered_file(
                            source_id=full_key,
                            path=rel_path,
                            parent_path=parent_path,
                            name=name,
                            size=int(fields.get("Size", "0")),
                            modified_time=fields.get("LastModified") or None,
                            etag=fields.get("ETag", "").strip('"') or None,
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
                if is_truncated and next_token:
                    cont_token = next_token
                    state.set_meta(cursor_key, cont_token)
                else:
                    state.delete_meta(cursor_key)
                    cont_token = None
                if on_page:
                    on_page(stats)
                if not cont_token:
                    break

            if not cont_token:
                state.set_meta("last_scan_completed_at", str(time.time()))
        finally:
            state.set_meta("scan_in_progress", "0")
        return stats

    async def open_download(self, record: FileRecord) -> DownloadHandle:
        resp = await self._request("HEAD", record.source_id)
        if resp.status_code == 404:
            raise SourceNotFoundError(f"S3 object not found: {record.source_id}")
        if resp.status_code >= 400:
            raise ProviderError(f"S3 HEAD failed ({resp.status_code})")
        size = int(resp.headers.get("Content-Length", record.size))
        return DownloadHandle(source_id=record.source_id, total_size=size)

    async def read_range(self, handle: DownloadHandle, start: int, end: int) -> bytes:
        expected_len = end - start + 1
        resp = await self._request("GET", handle.source_id, extra_headers={"Range": f"bytes={start}-{end}"})
        if resp.status_code == 404:
            raise SourceNotFoundError(f"S3 object disappeared: {handle.source_id}")
        if resp.status_code in (200, 206):
            data = resp.content
            if resp.status_code == 200 and len(data) > expected_len:
                data = data[start : end + 1]
            if len(data) != expected_len:
                raise ProviderError(f"S3 short read at {start}-{end}: expected {expected_len}, got {len(data)}")
            return data
        raise ProviderError(f"S3 range download failed ({resp.status_code}): {resp.text[:300]}")

    # --- Destination: Multipart Resumable Uploads (min 5 MiB parts) ---

    async def ensure_root(self, root_path: str) -> str:
        return root_path.strip("/")

    async def ensure_folder(self, rel_folder_path: str, dest_root_id: str) -> str:
        return join_rel_path(dest_root_id, rel_folder_path)

    def _dest_key(self, parent_id: str, name: str) -> str:
        return join_rel_path(parent_id, name)

    async def find_existing(self, *, parent_id: str, rel_path: str, record: FileRecord) -> Optional[str]:
        key = self._dest_key(parent_id, record.name)
        resp = await self._request("HEAD", key)
        if resp.status_code == 200 and int(resp.headers.get("Content-Length", -1)) == record.size:
            return key
        return None

    async def upload_empty(self, *, parent_id: str, rel_path: str, record: FileRecord) -> str:
        key = self._dest_key(parent_id, record.name)
        resp = await self._request(
            "PUT",
            key,
            payload=b"",
            extra_headers={"Content-Type": record.mime_type or "application/octet-stream"},
        )
        if resp.status_code >= 400:
            raise ProviderError(f"S3 empty PutObject failed ({resp.status_code}): {resp.text[:300]}")
        return key

    async def start_upload(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
        total_size: int,
    ) -> UploadSession:
        key = self._dest_key(parent_id, record.name)
        if total_size <= self.min_chunk_size:
            token = json.dumps({"mode": "single", "key": key, "mime_type": record.mime_type})
            return UploadSession(session_token=token, next_offset=0)

        resp = await self._request(
            "POST",
            key,
            query={"uploads": ""},
            extra_headers={"Content-Type": record.mime_type or "application/octet-stream"},
        )
        if resp.status_code >= 400:
            raise ProviderError(f"S3 CreateMultipartUpload failed ({resp.status_code}): {resp.text[:400]}")
        root = ET.fromstring(resp.text)
        upload_id = ""
        for elem in root:
            if _strip_ns(elem.tag) == "UploadId":
                upload_id = elem.text or ""
                break
        if not upload_id:
            raise ProviderError("S3 CreateMultipartUpload returned no UploadId")

        token = json.dumps({"mode": "multipart", "key": key, "upload_id": upload_id, "parts": []})
        return UploadSession(session_token=token, next_offset=0)

    async def resume_upload(
        self,
        *,
        session_token: str,
        total_size: int,
        expected_offset: int,
    ) -> Optional[UploadSession]:
        info = json.loads(session_token)
        if info.get("mode") == "single":
            return UploadSession(session_token=session_token, next_offset=0)

        key = info["key"]
        upload_id = info["upload_id"]
        resp = await self._request("GET", key, query={"uploadId": upload_id})
        if resp.status_code in (404, 410):
            return None
        if resp.status_code >= 400:
            raise ProviderError(f"S3 ListParts failed ({resp.status_code}): {resp.text[:300]}")

        root = ET.fromstring(resp.text)
        found_parts: List[Tuple[int, str, int]] = []
        for elem in root:
            if _strip_ns(elem.tag) == "Part":
                fields = {_strip_ns(c.tag): (c.text or "") for c in elem}
                found_parts.append(
                    (int(fields["PartNumber"]), fields["ETag"], int(fields.get("Size", "0")))
                )
        found_parts.sort(key=lambda t: t[0])

        contiguous: List[Dict[str, Any]] = []
        offset = 0
        expected_pn = 1
        for pn, etag, sz in found_parts:
            if pn != expected_pn:
                break
            contiguous.append({"part_number": pn, "etag": etag, "size": sz})
            offset += sz
            expected_pn += 1

        info["parts"] = contiguous
        return UploadSession(session_token=json.dumps(info), next_offset=offset)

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
        key = info["key"]

        if info.get("mode") == "single":
            resp = await self._request(
                "PUT",
                key,
                payload=chunk,
                extra_headers={"Content-Type": info.get("mime_type") or "application/octet-stream"},
            )
            if resp.status_code >= 400:
                raise ProviderError(f"S3 PutObject failed ({resp.status_code}): {resp.text[:400]}")
            return ChunkResult(completed=True, next_offset=total_size, dest_file_id=key)

        upload_id = info["upload_id"]
        parts: List[Dict[str, Any]] = info.get("parts", [])
        part_number = len(parts) + 1

        resp = await self._request(
            "PUT",
            key,
            query={"partNumber": str(part_number), "uploadId": upload_id},
            payload=chunk,
        )
        if resp.status_code in (404, 410):
            raise UploadSessionExpiredError("S3 multipart upload session not found / expired")
        if resp.status_code >= 400:
            raise ProviderError(f"S3 UploadPart {part_number} failed ({resp.status_code}): {resp.text[:400]}")

        etag = resp.headers.get("ETag") or resp.headers.get("etag") or ""
        parts.append({"part_number": part_number, "etag": etag, "size": len(chunk)})
        info["parts"] = parts
        new_token = json.dumps(info)
        next_offset = start + len(chunk)

        if not is_final:
            return ChunkResult(completed=False, next_offset=next_offset, updated_session_token=new_token)

        # CompleteMultipartUpload
        xml_parts = "".join(
            f"<Part><PartNumber>{p['part_number']}</PartNumber><ETag>{p['etag']}</ETag></Part>"
            for p in parts
        )
        xml_body = f"<CompleteMultipartUpload>{xml_parts}</CompleteMultipartUpload>".encode("utf-8")
        complete_resp = await self._request(
            "POST",
            key,
            query={"uploadId": upload_id},
            payload=xml_body,
            extra_headers={"Content-Type": "application/xml"},
        )
        if complete_resp.status_code >= 400:
            raise ProviderError(f"S3 CompleteMultipartUpload failed ({complete_resp.status_code}): {complete_resp.text[:400]}")
        return ChunkResult(completed=True, next_offset=total_size, dest_file_id=key, updated_session_token=new_token)
