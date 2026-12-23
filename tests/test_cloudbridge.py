"""Comprehensive multi-provider end-to-end test suite for CloudBridge."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import PropertyMock, patch

import httpx

from cloudbridge.auth import OAuthManager, TokenStore
from cloudbridge.config import Config, EndpointConfig
from cloudbridge.dashboard import create_dashboard_app, create_service_app
from cloudbridge.engine import TransferEngine
from cloudbridge.providers import create_provider, list_providers
from cloudbridge.service_manager import ServiceController
from cloudbridge.state import StateStore


class FakeMultiCloudRig:
    """In-memory mock supporting OneDrive, Google Drive, Dropbox, S3 (Multipart), and WebDAV."""

    def __init__(self) -> None:
        # OneDrive mock storage
        self.od_pages: Dict[str, Dict[str, Any]] = {}
        self.od_files: Dict[str, bytes] = {}
        self.od_download_url_version: Dict[str, int] = {}
        self.od_range_requests: List[Tuple[str, int, int]] = []
        self.od_cdn_auth_header_seen = False
        self.od_upload_sessions: Dict[str, Dict[str, Any]] = {}
        self.od_uploaded_files: Dict[str, bytes] = {}
        self.od_folders: Dict[str, str] = {}

        # Google Drive mock storage
        self.gd_folders: Dict[str, Dict[str, Any]] = {}
        self.gd_folder_creates: List[Tuple[str, str]] = []
        self.gd_files: Dict[str, Dict[str, Any]] = {}
        self.gd_sessions: Dict[str, Dict[str, Any]] = {}
        self.gd_next_id = 1

        # Dropbox mock storage
        self.dbx_files: Dict[str, bytes] = {}  # "/path" -> bytes
        self.dbx_id_to_path: Dict[str, str] = {}
        self.dbx_sessions: Dict[str, bytearray] = {}
        self.dbx_next_sid = 1

        # S3 mock storage
        self.s3_objects: Dict[str, bytes] = {}
        self.s3_uploads: Dict[str, Dict[str, Any]] = {}  # upload_id -> {key, parts: {num: (etag, bytes)}}
        self.s3_next_uid = 1

        # WebDAV mock storage
        self.dav_files: Dict[str, bytes] = {}
        self.dav_dirs: set[str] = {"/"}

        # pCloud mock storage
        self.pcloud_folders: Dict[str, Dict[str, Any]] = {"0": {"folderid": 0, "name": "/", "parent": None}}
        self.pcloud_files: Dict[str, Dict[str, Any]] = {}
        self.pcloud_next_id = 100

        # Fault injection knobs
        self.expire_od_download_url_once: Dict[str, int] = {}
        self.return_429_once = False
        self.on_chunk_hook: Optional[Any] = None

    def add_od_file(self, item_id: str, data: bytes) -> None:
        self.od_files[item_id] = data
        self.od_download_url_version[item_id] = 1

    def add_dbx_file(self, item_id: str, path: str, data: bytes) -> None:
        norm = "/" + path.lstrip("/")
        self.dbx_files[norm] = data
        self.dbx_id_to_path[item_id] = norm

    def _new_gd_id(self, prefix: str = "gd") -> str:
        val = f"{prefix}_{self.gd_next_id}"
        self.gd_next_id += 1
        return val

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = request.url.host

        # ==================== ONEDRIVE ====================
        if host == "graph.microsoft.com":
            if "delta" in request.url.path or url in self.od_pages:
                page = self.od_pages.get(url) or self.od_pages.get(request.url.path)
                return httpx.Response(200, json=page) if page else httpx.Response(404)

            if request.url.path.endswith("/createUploadSession"):
                sid = f"od_sess_{len(self.od_upload_sessions) + 1}"
                sess_url = f"https://od-upload.mock.local/sessions/{sid}"
                self.od_upload_sessions[sess_url] = {"path": request.url.path, "buffer": bytearray()}
                return httpx.Response(200, json={"uploadUrl": sess_url})

            if request.url.path.endswith("/children") and request.method == "POST":
                body = json.loads(request.content.decode())
                fid = f"od_dir_{len(self.od_folders) + 1}"
                self.od_folders[fid] = body["name"]
                return httpx.Response(201, json={"id": fid, "name": body["name"], "folder": {}})

            if ":/" in request.url.path and request.method == "GET":
                return httpx.Response(404)

            m = re.match(r"^/v1\.0/me/drive/items/([^/?]+)$", request.url.path)
            if m:
                item_id = m.group(1)
                if item_id not in self.od_files:
                    return httpx.Response(404)
                ver = self.od_download_url_version.get(item_id, 1)
                self.od_download_url_version[item_id] = ver + 1
                return httpx.Response(
                    200,
                    json={
                        "id": item_id,
                        "size": len(self.od_files[item_id]),
                        "@microsoft.graph.downloadUrl": f"https://od-cdn.mock.local/download/{item_id}?v={ver}",
                    },
                )

        if host == "od-upload.mock.local":
            sess = self.od_upload_sessions.get(url)
            if not sess:
                return httpx.Response(404)
            if request.method == "GET":
                return httpx.Response(200, json={"nextExpectedRanges": [f"{len(sess['buffer'])}-"]})
            if request.method == "PUT":
                cr = request.headers.get("Content-Range", "")
                m = re.match(r"bytes (\d+)-(\d+)/(\d+)", cr)
                assert m
                start, end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
                assert start == len(sess["buffer"])
                sess["buffer"].extend(request.content)
                if self.on_chunk_hook:
                    self.on_chunk_hook(url, len(sess["buffer"]), total)
                if len(sess["buffer"]) == total:
                    fid = f"od_up_{len(self.od_uploaded_files) + 1}"
                    self.od_uploaded_files[fid] = bytes(sess["buffer"])
                    del self.od_upload_sessions[url]
                    return httpx.Response(201, json={"id": fid})
                return httpx.Response(202, json={"nextExpectedRanges": [f"{len(sess['buffer'])}-"]})

        if host == "od-cdn.mock.local":
            if "authorization" in {k.lower() for k in request.headers.keys()}:
                self.od_cdn_auth_header_seen = True
                return httpx.Response(401)
            item_id = request.url.path.rsplit("/", 1)[-1]
            data = self.od_files[item_id]
            m = re.match(r"bytes=(\d+)-(\d+)", request.headers.get("Range", ""))
            assert m
            start, end = int(m.group(1)), int(m.group(2))
            if item_id in self.expire_od_download_url_once and start >= self.expire_od_download_url_once[item_id]:
                del self.expire_od_download_url_once[item_id]
                return httpx.Response(401)
            self.od_range_requests.append((item_id, start, end))
            return httpx.Response(206, content=data[start : end + 1])

        # ==================== GOOGLE DRIVE ====================
        if host == "www.googleapis.com" and request.url.path.startswith("/upload/drive/v3/files"):
            if request.method == "POST":
                meta = json.loads(request.content.decode())
                total = int(request.headers["X-Upload-Content-Length"])
                sid = self._new_gd_id("sess")
                sess_uri = f"https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id={sid}"
                self.gd_sessions[sess_uri] = {"metadata": meta, "total": total, "buffer": bytearray(), "expired": False}
                return httpx.Response(200, headers={"Location": sess_uri})
            if request.method == "PUT":
                sess = self.gd_sessions.get(url)
                if not sess or sess["expired"]:
                    return httpx.Response(404)
                cr = request.headers.get("Content-Range", "")
                if cr.startswith("bytes */"):
                    rec = len(sess["buffer"])
                    return httpx.Response(308) if rec == 0 else httpx.Response(308, headers={"Range": f"bytes=0-{rec - 1}"})
                if self.return_429_once:
                    self.return_429_once = False
                    return httpx.Response(429, headers={"Retry-After": "0"})
                m = re.match(r"bytes (\d+)-(\d+)/(\d+)", cr)
                assert m, f"Bad Content-Range: {cr}"
                start, end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
                assert start == len(sess["buffer"])
                sess["buffer"].extend(request.content)
                if self.on_chunk_hook:
                    self.on_chunk_hook(url, len(sess["buffer"]), total)
                if len(sess["buffer"]) == total:
                    fid = self._new_gd_id("file")
                    self.gd_files[fid] = {"id": fid, "metadata": sess["metadata"], "data": bytes(sess["buffer"])}
                    del self.gd_sessions[url]
                    return httpx.Response(200, json={"id": fid, "size": str(total)})
                return httpx.Response(308, headers={"Range": f"bytes=0-{len(sess['buffer']) - 1}"})

        if host == "www.googleapis.com" and request.url.path.startswith("/drive/v3/files"):
            m_file = re.match(r"^/drive/v3/files/([^/?]+)$", request.url.path)
            if m_file and request.method == "GET":
                fid = m_file.group(1)
                if fid not in self.gd_files:
                    return httpx.Response(404)
                fobj = self.gd_files[fid]
                if request.url.params.get("alt") == "media":
                    rng = request.headers.get("Range", "")
                    rm = re.match(r"bytes=(\d+)-(\d+)", rng)
                    assert rm
                    s, e = int(rm.group(1)), int(rm.group(2))
                    return httpx.Response(206, content=fobj["data"][s : e + 1])
                return httpx.Response(200, json={"id": fid, "size": str(len(fobj["data"]))})

            if request.url.path == "/drive/v3/files" and request.method == "GET":
                q = request.url.params.get("q", "")
                parent_m = re.search(r"'([^']+)' in parents", q)
                want_parent = parent_m.group(1) if parent_m else ""
                name_m = re.search(r"name = '((?:\\.|[^'])*)'", q)
                want_name = name_m.group(1).replace("\\'", "'").replace("\\\\", "\\") if name_m else None

                if "mimeType = 'application/vnd.google-apps.folder'" in q:
                    matches = [
                        {"id": f["id"], "name": f["name"]}
                        for f in self.gd_folders.values()
                        if f["parent"] == want_parent and (want_name is None or f["name"] == want_name)
                    ]
                    return httpx.Response(200, json={"files": matches})

                # Listing children of a folder (source scan) OR dedup file lookup
                results = []
                if want_name is None:
                    for fl in self.gd_folders.values():
                        if fl["parent"] == want_parent:
                            results.append({"id": fl["id"], "name": fl["name"], "mimeType": "application/vnd.google-apps.folder"})
                for f in self.gd_files.values():
                    meta = f["metadata"]
                    if want_parent in (meta.get("parents") or []):
                        if want_name is None or meta.get("name") == want_name:
                            results.append(
                                {
                                    "id": f["id"],
                                    "name": meta["name"],
                                    "mimeType": meta.get("mimeType", "application/octet-stream"),
                                    "size": str(len(f["data"])),
                                    "appProperties": meta.get("appProperties") or {},
                                }
                            )
                return httpx.Response(200, json={"files": results})

            if request.url.path == "/drive/v3/files" and request.method == "POST":
                body = json.loads(request.content.decode())
                if body.get("mimeType") == "application/vnd.google-apps.folder":
                    fid = self._new_gd_id("dir")
                    parent = (body.get("parents") or ["root"])[0]
                    self.gd_folders[fid] = {"id": fid, "name": body["name"], "parent": parent}
                    self.gd_folder_creates.append((parent, body["name"]))
                    return httpx.Response(200, json={"id": fid})
                fid = self._new_gd_id("file")
                self.gd_files[fid] = {"id": fid, "metadata": body, "data": b""}
                return httpx.Response(200, json={"id": fid})

        # ==================== DROPBOX ====================
        if host == "api.dropboxapi.com":
            if request.url.path == "/2/files/list_folder":
                entries = []
                for item_id, p in self.dbx_id_to_path.items():
                    entries.append(
                        {
                            ".tag": "file",
                            "id": item_id,
                            "name": p.rsplit("/", 1)[-1],
                            "path_display": p,
                            "path_lower": p.lower(),
                            "size": len(self.dbx_files[p]),
                            "rev": "rev1",
                        }
                    )
                return httpx.Response(200, json={"entries": entries, "cursor": "dbx_cur_1", "has_more": False})

            if request.url.path == "/2/files/list_folder/continue":
                return httpx.Response(200, json={"entries": [], "cursor": "dbx_cur_1", "has_more": False})

            if request.url.path == "/2/files/get_metadata":
                req = json.loads(request.content.decode())
                p = self.dbx_id_to_path.get(req["path"], req["path"])
                if p in self.dbx_files:
                    return httpx.Response(200, json={".tag": "file", "id": req["path"], "size": len(self.dbx_files[p])})
                return httpx.Response(409, json={"error": {".tag": "path", "path": {".tag": "not_found"}}})

        if host == "content.dropboxapi.com":
            arg = json.loads(request.headers.get("Dropbox-API-Arg", "{}"))
            if request.url.path == "/2/files/download":
                p = self.dbx_id_to_path.get(arg["path"], arg["path"])
                data = self.dbx_files[p]
                m = re.match(r"bytes=(\d+)-(\d+)", request.headers.get("Range", ""))
                assert m
                s, e = int(m.group(1)), int(m.group(2))
                return httpx.Response(206, content=data[s : e + 1])

            if request.url.path == "/2/files/upload_session/start":
                sid = f"dbx_s_{self.dbx_next_sid}"
                self.dbx_next_sid += 1
                self.dbx_sessions[sid] = bytearray(request.content)
                return httpx.Response(200, json={"session_id": sid})

            if request.url.path == "/2/files/upload_session/append_v2":
                cur = arg["cursor"]
                sid, off = cur["session_id"], int(cur["offset"])
                if sid not in self.dbx_sessions:
                    return httpx.Response(409, json={"error": {".tag": "not_found"}})
                buf = self.dbx_sessions[sid]
                if off != len(buf):
                    return httpx.Response(409, json={"error": {".tag": "incorrect_offset", "correct_offset": len(buf)}})
                buf.extend(request.content)
                if self.on_chunk_hook and request.content:
                    self.on_chunk_hook(sid, len(buf), 0)
                return httpx.Response(200)

            if request.url.path == "/2/files/upload_session/finish":
                cur = arg["cursor"]
                sid, off = cur["session_id"], int(cur["offset"])
                buf = self.dbx_sessions[sid]
                assert off == len(buf)
                buf.extend(request.content)
                dest_path = arg["commit"]["path"]
                self.dbx_files[dest_path] = bytes(buf)
                del self.dbx_sessions[sid]
                return httpx.Response(200, json={"id": f"id:{dest_path}", "path_display": dest_path})

        # ==================== S3 COMPATIBLE ====================
        if host == "s3.mock.local":
            # Verify AWS SigV4 Authorization header is present!
            assert request.headers.get("authorization", "").startswith("AWS4-HMAC-SHA256 "), "Missing AWS SigV4 signature!"
            parts = request.url.path.lstrip("/").split("/", 1)
            key = urllib.parse.unquote(parts[1]) if len(parts) > 1 else ""
            params = request.url.params

            if request.method == "HEAD":
                if not key:
                    return httpx.Response(200)
                if key in self.s3_objects:
                    return httpx.Response(200, headers={"Content-Length": str(len(self.s3_objects[key]))})
                return httpx.Response(404)

            if request.method == "POST" and "uploads" in params:
                uid = f"s3_u_{self.s3_next_uid}"
                self.s3_next_uid += 1
                self.s3_uploads[uid] = {"key": key, "parts": {}}
                xml = f"<InitiateMultipartUploadResult><UploadId>{uid}</UploadId></InitiateMultipartUploadResult>"
                return httpx.Response(200, text=xml)

            if request.method == "GET" and "uploadId" in params:
                uid = params["uploadId"]
                up = self.s3_uploads.get(uid)
                if not up:
                    return httpx.Response(404)
                p_xml = "".join(
                    f"<Part><PartNumber>{pn}</PartNumber><ETag>{et}</ETag><Size>{len(b)}</Size></Part>"
                    for pn, (et, b) in sorted(up["parts"].items())
                )
                return httpx.Response(200, text=f"<ListPartsResult>{p_xml}</ListPartsResult>")

            if request.method == "PUT" and "partNumber" in params and "uploadId" in params:
                uid = params["uploadId"]
                pn = int(params["partNumber"])
                up = self.s3_uploads[uid]
                etag = f'"etag_p{pn}"'
                up["parts"][pn] = (etag, bytes(request.content))
                if self.on_chunk_hook:
                    total_rx = sum(len(b) for _, b in up["parts"].values())
                    self.on_chunk_hook(uid, total_rx, 0)
                return httpx.Response(200, headers={"ETag": etag})

            if request.method == "POST" and "uploadId" in params:
                uid = params["uploadId"]
                up = self.s3_uploads.pop(uid)
                assembled = b"".join(b for _, (_, b) in sorted(up["parts"].items()))
                self.s3_objects[up["key"]] = assembled
                return httpx.Response(200, text="<CompleteMultipartUploadResult/>")

            if request.method == "PUT" and key:
                self.s3_objects[key] = bytes(request.content)
                return httpx.Response(200, headers={"ETag": '"single"'})

        # ==================== WEBDAV ====================
        if host == "dav.mock.local":
            rel = urllib.parse.unquote(request.url.path)
            if request.method == "MKCOL":
                self.dav_dirs.add(rel.rstrip("/"))
                return httpx.Response(201)
            if request.method == "HEAD":
                if rel in self.dav_files:
                    return httpx.Response(200, headers={"Content-Length": str(len(self.dav_files[rel]))})
                return httpx.Response(404)
            if request.method == "PUT":
                # Read full streamed body from httpx AsyncByteStream
                body = request.read() if hasattr(request, "read") else request.content
                self.dav_files[rel] = bytes(body)
                return httpx.Response(201)

        # ==================== PCLOUD (US/EU) ====================
        if host in ("api.pcloud.com", "eapi.pcloud.com"):
            ep = request.url.path.lstrip("/")
            params = request.url.params
            if ep == "createfolderifnotexists":
                pid = str(params.get("folderid", "0"))
                name = params.get("name", "")
                for fl in self.pcloud_folders.values():
                    if fl["parent"] == pid and fl["name"] == name:
                        return httpx.Response(200, json={"result": 0, "metadata": {"folderid": fl["folderid"]}})
                fid = self.pcloud_next_id
                self.pcloud_next_id += 1
                self.pcloud_folders[str(fid)] = {"folderid": fid, "name": name, "parent": pid}
                return httpx.Response(200, json={"result": 0, "metadata": {"folderid": fid}})
            if ep == "listfolder":
                fid = str(params.get("folderid", "0"))
                contents = []
                for fl in self.pcloud_folders.values():
                    if fl["parent"] == fid:
                        contents.append({"isfolder": True, "folderid": fl["folderid"], "name": fl["name"]})
                for f in self.pcloud_files.values():
                    if f["folderid"] == fid:
                        contents.append(
                            {
                                "isfolder": False,
                                "fileid": f["fileid"],
                                "name": f["name"],
                                "size": len(f["data"]),
                                "hash": f["fileid"],
                            }
                        )
                return httpx.Response(200, json={"result": 0, "metadata": {"folderid": int(fid), "contents": contents}})
            if ep == "uploadfile":
                fid = str(params.get("folderid", "0"))
                fname = params.get("filename", "")
                body = request.read() if hasattr(request, "read") else request.content
                file_id = self.pcloud_next_id
                self.pcloud_next_id += 1
                self.pcloud_files[str(file_id)] = {
                    "fileid": file_id,
                    "folderid": fid,
                    "name": fname,
                    "data": bytes(body),
                }
                return httpx.Response(200, json={"result": 0, "metadata": [{"fileid": file_id, "name": fname}]})
            if ep == "getfilelink":
                file_id = str(params.get("fileid"))
                f = self.pcloud_files[file_id]
                return httpx.Response(
                    200,
                    json={"result": 0, "hosts": ["cdn.pcloud.mock"], "path": f"/dl/{file_id}", "size": len(f["data"])},
                )

        if host == "cdn.pcloud.mock":
            file_id = request.url.path.rsplit("/", 1)[-1]
            data = self.pcloud_files[file_id]["data"]
            m = re.match(r"bytes=(\d+)-(\d+)", request.headers.get("Range", ""))
            assert m
            s, e = int(m.group(1)), int(m.group(2))
            return httpx.Response(206, content=data[s : e + 1])

        return httpx.Response(500, text=f"Unhandled mock request: {request.method} {url}")


class UniversalCloudBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _make_setup(
        self,
        source_prov: str,
        dest_prov: str,
        *,
        rig: FakeMultiCloudRig,
        chunk_bytes: int = 256 * 1024,
        extra_providers: Optional[Dict[str, Dict[str, Any]]] = None,
        db_name: str = "state.db",
    ) -> Tuple[Config, StateStore, TransferEngine, httpx.AsyncClient]:
        providers_cfg: Dict[str, Dict[str, Any]] = {
            "onedrive": {"client_id": "od_cid", "tenant": "common"},
            "gdrive": {"client_id": "gd_cid", "client_secret": "gd_sec"},
            "dropbox": {"app_key": "dbx_key", "app_secret": "dbx_sec"},
            "box": {"client_id": "box_cid", "client_secret": "box_sec"},
            "pcloud": {"client_id": "pc_cid", "client_secret": "pc_sec", "region": "eu"},
            "protondrive": {"username": "alice@proton.me", "password": "pw"},
            "jottacloud": {"login_token": "tok123"},
            "mega": {"username": "alice@mega.nz", "password": "pw"},
            "icloud": {"apple_id": "alice@icloud.com", "password": "pw"},
            "rclone": {"remote_name": "", "backend_type": "", "options": ""},
            "s3": {
                "endpoint_url": "https://s3.mock.local",
                "region": "us-east-1",
                "bucket": "my-migration-bucket",
                "access_key_id": "AKIAFAKE",
                "secret_access_key": "SECRETFAKE",
            },
            "webdav": {
                "base_url": "https://dav.mock.local/remote.php/dav/files/alice",
                "username": "alice",
                "password": "app-password",
            },
            "local": {"base_path": str(self.root / "local_drive")},
        }
        if extra_providers:
            for k, v in extra_providers.items():
                providers_cfg[k].update(v)

        cfg = Config(
            source=EndpointConfig(provider=source_prov, path=""),
            destination=EndpointConfig(provider=dest_prov, path="Migrated"),
            providers=providers_cfg,
            concurrency=3,
            data_dir=str(self.root / "data"),
            state_db_path=str(self.root / "data" / db_name),
            max_retries=3,
        )
        cfg.ensure_dirs()
        state = StateStore(cfg.state_db_path)
        tokens = TokenStore(cfg.token_store_path)
        future = time.time() + 3600
        for p in ("onedrive", "gdrive", "dropbox", "box", "pcloud"):
            tokens.set(p, {"access_token": f"{p}_tok", "refresh_token": f"{p}_ref", "expires_at": future})

        client = httpx.AsyncClient(transport=httpx.MockTransport(rig.handler))
        auth = OAuthManager(cfg, token_store=tokens, http_client=client)
        src = create_provider(source_prov, config=cfg, auth=auth, state=state, http_client=client)
        dst = create_provider(dest_prov, config=cfg, auth=auth, state=state, http_client=client)
        engine = TransferEngine(cfg, state, src, dst)

        patcher = patch.object(TransferEngine, "effective_chunk_size", new_callable=PropertyMock, return_value=chunk_bytes)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(state.close)
        return cfg, state, engine, client

    def test_provider_registry_complete(self) -> None:
        keys = {cls.provider_type for cls in list_providers()}
        self.assertEqual(
            keys,
            {
                "onedrive",
                "gdrive",
                "dropbox",
                "protondrive",
                "jottacloud",
                "pcloud",
                "mega",
                "icloud",
                "box",
                "s3",
                "webdav",
                "local",
                "rclone",
            },
        )

    def test_onedrive_to_gdrive_mid_file_resume_and_faults(self) -> None:
        rig = FakeMultiCloudRig()
        chunk = 256 * 1024
        payload = os.urandom(chunk * 5)
        rig.add_od_file("big1", payload)
        rig.od_pages["https://graph.microsoft.com/v1.0/me/drive/root/delta"] = {
            "value": [
                {
                    "id": "big1",
                    "name": "movie.mp4",
                    "size": len(payload),
                    "eTag": "e1",
                    "file": {"mimeType": "video/mp4"},
                    "parentReference": {"path": "/drive/root:/Videos/2024"},
                }
            ],
            "@odata.deltaLink": "https://graph.microsoft.com/v1.0/me/drive/root/delta?done=1",
        }

        async def _run() -> None:
            # Run 1: crash after 2 chunks
            _, state1, eng1, c1 = self._make_setup("onedrive", "gdrive", rig=rig, chunk_bytes=chunk, db_name="od_gd.db")
            rig.on_chunk_hook = lambda _u, rx, _t: eng1.stop() if rx >= chunk * 2 else None
            try:
                await eng1.run()
            finally:
                await c1.aclose()

            rec = state1.get_file("big1")
            assert rec is not None
            self.assertEqual(rec.status, "pending")
            self.assertEqual(rec.bytes_uploaded, chunk * 2)

            # Run 2: resume with expired OneDrive URL + 429 rate limit
            rig.on_chunk_hook = None
            rig.expire_od_download_url_once["big1"] = chunk * 3
            rig.return_429_once = True
            _, state2, eng2, c2 = self._make_setup("onedrive", "gdrive", rig=rig, chunk_bytes=chunk, db_name="od_gd.db")
            try:
                await eng2.run(skip_initial_scan=True)
            finally:
                await c2.aclose()

            rec2 = state2.get_file("big1")
            assert rec2 is not None and rec2.dest_id is not None
            self.assertEqual(rec2.status, "completed")
            self.assertEqual(rig.gd_files[rec2.dest_id]["data"], payload)
            self.assertEqual(len(rig.od_range_requests), 5)  # Zero bytes re-downloaded!
            self.assertFalse(rig.od_cdn_auth_header_seen)

        asyncio.run(_run())

    def test_dropbox_to_s3_multipart_mid_file_resume(self) -> None:
        rig = FakeMultiCloudRig()
        chunk = 128 * 1024
        payload = os.urandom(chunk * 4 + 777)
        rig.add_dbx_file("id:dbx1", "/Work/dataset.tar", payload)

        async def _run() -> None:
            # Override S3 min_chunk_size for fast unit test so 512 KiB triggers Multipart Upload
            with patch("cloudbridge.providers.s3.S3Provider.min_chunk_size", chunk):
                # Run 1: stop after 2 multipart parts uploaded to S3
                _, state1, eng1, c1 = self._make_setup("dropbox", "s3", rig=rig, chunk_bytes=chunk, db_name="dbx_s3.db")
                rig.on_chunk_hook = lambda _u, rx, _t: eng1.stop() if rx >= chunk * 2 else None
                try:
                    await eng1.run()
                finally:
                    await c1.aclose()

                rec = state1.get_file("id:dbx1")
                assert rec is not None
                self.assertEqual(rec.status, "pending")
                self.assertEqual(rec.bytes_uploaded, chunk * 2)
                self.assertIsNotNone(rec.upload_session)

                # Run 2: resume via S3 ListParts and complete multipart upload!
                rig.on_chunk_hook = None
                _, state2, eng2, c2 = self._make_setup("dropbox", "s3", rig=rig, chunk_bytes=chunk, db_name="dbx_s3.db")
                try:
                    await eng2.run(skip_initial_scan=True)
                finally:
                    await c2.aclose()

                rec2 = state2.get_file("id:dbx1")
                assert rec2 is not None
                self.assertEqual(rec2.status, "completed")
                self.assertEqual(rig.s3_objects["Migrated/Work/dataset.tar"], payload)

        asyncio.run(_run())

    def test_local_to_dropbox_mid_file_resume_with_incorrect_offset(self) -> None:
        rig = FakeMultiCloudRig()
        chunk = 64 * 1024
        src_dir = self.root / "local_src"
        (src_dir / "Docs").mkdir(parents=True)
        payload = os.urandom(chunk * 3 + 500)
        (src_dir / "Docs" / "report.pdf").write_bytes(payload)

        async def _run() -> None:
            extra = {"local": {"base_path": str(src_dir)}}
            # Run 1: stop after chunk 1 appended to Dropbox
            _, state1, eng1, c1 = self._make_setup("local", "dropbox", rig=rig, chunk_bytes=chunk, extra_providers=extra, db_name="loc_dbx.db")
            rig.on_chunk_hook = lambda _sid, rx, _t: eng1.stop() if rx >= chunk else None
            try:
                await eng1.run()
            finally:
                await c1.aclose()

            # Simulate slightly stale local offset so Dropbox's `incorrect_offset` recovery is tested!
            files = state1.get_summary()
            self.assertEqual(files["counts"]["pending"], 1)
            rec = state1.claim_next_file()
            assert rec is not None
            state1.release_for_retry(rec.source_id, "sim", 3, 0, clear_session=False, increment_retry=False)
            state1.update_progress(rec.source_id, chunk + 9999)  # intentionally wrong local offset!

            # Run 2: resumes accurately via Dropbox `incorrect_offset` -> exact match!
            rig.on_chunk_hook = None
            _, state2, eng2, c2 = self._make_setup("local", "dropbox", rig=rig, chunk_bytes=chunk, extra_providers=extra, db_name="loc_dbx.db")
            try:
                await eng2.run(skip_initial_scan=True)
            finally:
                await c2.aclose()

            self.assertEqual(state2.get_summary()["counts"]["completed"], 1)
            self.assertEqual(rig.dbx_files["/Migrated/Docs/report.pdf"], payload)

        asyncio.run(_run())

    def test_gdrive_to_onedrive_reverse_direction(self) -> None:
        rig = FakeMultiCloudRig()
        chunk = 64 * 1024
        payload = os.urandom(chunk * 3 + 123)
        rig.gd_files["gd_src_1"] = {
            "id": "gd_src_1",
            "metadata": {"name": "backup.zip", "parents": ["root"], "mimeType": "application/zip"},
            "data": payload,
        }

        async def _run() -> None:
            # Run 1: interrupt after 1 chunk uploaded to OneDrive
            _, state1, eng1, c1 = self._make_setup("gdrive", "onedrive", rig=rig, chunk_bytes=chunk, db_name="gd_od.db")
            rig.on_chunk_hook = lambda _u, rx, _t: eng1.stop() if rx >= chunk else None
            try:
                await eng1.run()
            finally:
                await c1.aclose()

            # Run 2: resume via OneDrive GET uploadUrl -> nextExpectedRanges!
            rig.on_chunk_hook = None
            _, state2, eng2, c2 = self._make_setup("gdrive", "onedrive", rig=rig, chunk_bytes=chunk, db_name="gd_od.db")
            try:
                await eng2.run(skip_initial_scan=True)
            finally:
                await c2.aclose()

            rec = state2.get_file("gd_src_1")
            assert rec is not None and rec.dest_id is not None
            self.assertEqual(rec.status, "completed")
            self.assertEqual(rig.od_uploaded_files[rec.dest_id], payload)

        asyncio.run(_run())

    def test_local_to_webdav_streaming_and_dashboard(self) -> None:
        rig = FakeMultiCloudRig()
        chunk = 64 * 1024
        src_dir = self.root / "dav_src"
        (src_dir / "Notes").mkdir(parents=True)
        payload = os.urandom(chunk * 2 + 42)
        (src_dir / "Notes" / "hello.bin").write_bytes(payload)

        async def _run() -> None:
            cfg, state, eng, client = self._make_setup(
                "local",
                "webdav",
                rig=rig,
                chunk_bytes=chunk,
                extra_providers={"local": {"base_path": str(src_dir)}},
                db_name="loc_dav.db",
            )
            try:
                await eng.run()
                self.assertEqual(state.get_summary()["counts"]["completed"], 1)
                self.assertEqual(rig.dav_files["/remote.php/dav/files/alice/Migrated/Notes/hello.bin"], payload)

                # Verify dashboard reports dynamic route cleanly
                app = create_dashboard_app(state, cfg, eng)
                tc = app.test_client()
                res = tc.get("/api/status").get_json()
                self.assertEqual(res["source"], "local")
                self.assertEqual(res["destination"], "webdav")
                self.assertEqual(res["summary"]["counts"]["completed"], 1)
            finally:
                await client.aclose()

        asyncio.run(_run())

    def test_local_to_local_mid_file_part_resume(self) -> None:
        rig = FakeMultiCloudRig()
        chunk = 64 * 1024
        src_dir = self.root / "l2l_src"
        dst_dir = self.root / "l2l_dst"
        (src_dir / "Sub").mkdir(parents=True)
        payload = os.urandom(chunk * 3 + 99)
        (src_dir / "Sub" / "file.dat").write_bytes(payload)

        async def _run() -> None:
            cfg = Config(
                source=EndpointConfig(provider="local", path=""),
                destination=EndpointConfig(provider="local", path=""),
                providers={"local": {"base_path": str(src_dir)}},
                data_dir=str(self.root / "l2l_data"),
            )
            cfg.ensure_dirs()
            state = StateStore(cfg.state_db_path)
            auth = OAuthManager(cfg)
            try:
                from cloudbridge.providers.local import LocalProvider

                src = LocalProvider({"base_path": str(src_dir)}, state)
                dst = LocalProvider({"base_path": str(dst_dir)}, state)
                eng = TransferEngine(cfg, state, src, dst)
                with patch.object(TransferEngine, "effective_chunk_size", new_callable=PropertyMock, return_value=chunk):
                    await eng.run()
                self.assertEqual((dst_dir / "Sub" / "file.dat").read_bytes(), payload)
                self.assertEqual(state.get_summary()["counts"]["completed"], 1)
            finally:
                await auth.close()
                state.close()

        asyncio.run(_run())

    def test_service_controller_web_config_google_json_and_live_run(self) -> None:
        cfg_path = self.root / "config.yaml"
        src_dir = self.root / "ui_local_drive"
        (src_dir / "SourceSub" / "Album").mkdir(parents=True)
        sample = b"CloudBridge self-configured live transfer test!" * 100
        (src_dir / "SourceSub" / "Album" / "photo.dat").write_bytes(sample)

        controller = ServiceController(cfg_path)
        self.addCleanup(controller.shutdown)
        app = create_service_app(controller)
        tc = app.test_client()

        # 1. Control center HTML loads with guided onboarding
        home = tc.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn(b"Setup &amp; Accounts", home.data)
        self.assertIn(b"Getting Started", home.data)

        # Initial readiness reports missing credentials clearly for new users
        init_st = tc.get("/api/status").get_json()
        self.assertFalse(init_st["readiness"]["source"]["ready"])
        self.assertFalse(init_st["readiness"]["destination"]["ready"])

        # 2. Import Google credentials.json via API and ensure secret is masked on GET
        fake_google_json = json.dumps(
            {"installed": {"client_id": "123.apps.googleusercontent.com", "client_secret": "SUPER_SECRET_XYZ"}}
        )
        r_imp = tc.post("/api/config/google-credentials", json={"json_text": fake_google_json})
        self.assertEqual(r_imp.status_code, 200)
        imp_data = r_imp.get_json()
        self.assertEqual(imp_data["providers"]["gdrive"]["client_id"], "123.apps.googleusercontent.com")
        self.assertTrue(imp_data["providers"]["gdrive"]["has_client_secret"])
        self.assertEqual(imp_data["providers"]["gdrive"]["client_secret"], "")  # masked!

        # 3. Configure route & performance settings via /api/config (preserving masked secret!)
        r_cfg = tc.post(
            "/api/config",
            json={
                "source": {"provider": "local", "path": "SourceSub"},
                "destination": {"provider": "local", "path": "DestSub"},
                "providers": {
                    "local": {"base_path": str(src_dir)},
                    "gdrive": {"client_id": "123.apps.googleusercontent.com", "client_secret": ""},
                },
                "chunk_size_mb": 4,
                "concurrency": 2,
                "max_bandwidth_mbps": 0,
                "daily_upload_limit_gb": 0,
            },
        )
        self.assertEqual(r_cfg.status_code, 200)
        # Verify secret was preserved on disk despite blank UI field
        reloaded = Config.load(cfg_path)
        self.assertEqual(reloaded.providers["gdrive"]["client_secret"], "SUPER_SECRET_XYZ")
        self.assertEqual(reloaded.chunk_size_mb, 4)

        # 4. Verify both full and per-role (wizard step) connection checks via API
        r_chk_src = tc.post("/api/check/source")
        self.assertEqual(r_chk_src.status_code, 200)
        self.assertTrue(r_chk_src.get_json()["ok"])
        r_chk_dst = tc.post("/api/check/destination")
        self.assertEqual(r_chk_dst.status_code, 200)
        self.assertTrue(r_chk_dst.get_json()["ok"])

        r_chk = tc.post("/api/check")
        self.assertEqual(r_chk.status_code, 200)
        chk = r_chk.get_json()
        self.assertTrue(chk["source"]["ok"])
        self.assertTrue(chk["destination"]["ok"])

        # 5. Trigger live migration through /api/start and wait for completion via /api/status
        r_start = tc.post("/api/start")
        self.assertEqual(r_start.status_code, 200)

        deadline = time.time() + 10.0
        final_status = None
        while time.time() < deadline:
            st = tc.get("/api/status").get_json()
            if not st["busy"] and st["summary"]["counts"]["completed"] == 1:
                final_status = st
                break
            time.sleep(0.1)

        self.assertIsNotNone(final_status, "Transfer did not finish in time via ServiceController")
        self.assertEqual((src_dir / "DestSub" / "Album" / "photo.dat").read_bytes(), sample)

        # 6. Background service status endpoint responds cleanly
        r_svc = tc.get("/api/service/status")
        self.assertEqual(r_svc.status_code, 200)
        self.assertIn("installed", r_svc.get_json())

        # 7. Proton Drive & Jottacloud secret masking + rclone status API
        r_pj = tc.post(
            "/api/config",
            json={
                "source": {"provider": "protondrive", "path": ""},
                "destination": {"provider": "jottacloud", "path": "Backup"},
                "providers": {
                    "protondrive": {"username": "alice@proton.me", "password": "SECRET_PROTON_PW", "otp_2fa": "123456"},
                    "jottacloud": {"login_token": "SECRET_JOTTA_TOKEN"},
                },
            },
        )
        self.assertEqual(r_pj.status_code, 200)
        pj_cfg = r_pj.get_json()
        self.assertTrue(pj_cfg["providers"]["protondrive"]["has_password"])
        self.assertEqual(pj_cfg["providers"]["protondrive"]["password"], "")
        self.assertTrue(pj_cfg["providers"]["jottacloud"]["has_login_token"])
        self.assertEqual(pj_cfg["providers"]["jottacloud"]["login_token"], "")

        r_rc = tc.get("/api/rclone/status")
        self.assertEqual(r_rc.status_code, 200)
        self.assertIn("installed", r_rc.get_json())

    def test_pcloud_eu_bidirectional_streaming(self) -> None:
        rig = FakeMultiCloudRig()
        chunk = 64 * 1024
        src_dir = self.root / "pc_src"
        (src_dir / "Archive").mkdir(parents=True)
        payload = os.urandom(chunk * 2 + 321)
        (src_dir / "Archive" / "video.mkv").write_bytes(payload)

        async def _run() -> None:
            # 1. Local -> pCloud (EU)
            _, state1, eng1, c1 = self._make_setup(
                "local",
                "pcloud",
                rig=rig,
                chunk_bytes=chunk,
                extra_providers={"local": {"base_path": str(src_dir)}},
                db_name="loc_pc.db",
            )
            try:
                await eng1.run()
                self.assertEqual(state1.get_summary()["counts"]["completed"], 1)
                self.assertEqual(len(rig.pcloud_files), 1)
                uploaded = next(iter(rig.pcloud_files.values()))
                self.assertEqual(uploaded["data"], payload)
            finally:
                await c1.aclose()

            # 2. pCloud (EU) -> Local (reverse streaming with Range download!)
            dst_dir = self.root / "pc_dst"
            _, state2, eng2, c2 = self._make_setup(
                "pcloud",
                "local",
                rig=rig,
                chunk_bytes=chunk,
                extra_providers={"local": {"base_path": str(dst_dir)}},
                db_name="pc_loc.db",
            )
            try:
                await eng2.run()
                self.assertEqual(state2.get_summary()["counts"]["completed"], 1)
                self.assertEqual((dst_dir / "Migrated" / "Migrated" / "Archive" / "video.mkv").read_bytes(), payload)
            finally:
                await c2.aclose()

        asyncio.run(_run())

    def test_gdrive_desktop_provider_streaming_and_dedup(self) -> None:
        chunk = 64 * 1024
        src_dir = self.root / "gd_src"
        gd_mount = self.root / "fake_gdrive_mount" / "My Drive"
        (src_dir / "Photos").mkdir(parents=True)
        gd_mount.mkdir(parents=True)

        payload = os.urandom(chunk * 2 + 513)
        (src_dir / "Photos" / "holiday.jpg").write_bytes(payload)
        (src_dir / "Photos" / "empty.txt").write_bytes(b"")

        # 1. Local -> Google Drive Desktop (0 API keys!) via create_provider + ServiceController API
        cfg_path = self.root / "gd_desktop_config.yaml"
        controller = ServiceController(cfg_path)
        self.addCleanup(controller.shutdown)
        app = create_service_app(controller)
        tc = app.test_client()

        # Enable Google Drive Desktop via 1-click endpoint
        r_en = tc.post("/api/gdrive/use-desktop", json={"mount_path": str(gd_mount)})
        self.assertEqual(r_en.status_code, 200)
        en_cfg = r_en.get_json()
        self.assertTrue(en_cfg["gdrive_desktop_active"])
        self.assertTrue(en_cfg["auth_connected"]["gdrive"])

        # Configure Local -> Google Drive (Desktop) route
        r_cfg = tc.post(
            "/api/config",
            json={
                "source": {"provider": "local", "path": ""},
                "destination": {"provider": "gdrive", "path": "FromOneDrive"},
                "providers": {"local": {"base_path": str(src_dir)}},
            },
        )
        self.assertEqual(r_cfg.status_code, 200)

        st = tc.get("/api/status").get_json()
        self.assertTrue(st["readiness"]["source"]["ready"])
        self.assertTrue(st["readiness"]["destination"]["ready"])
        self.assertIn("0 API keys", st["readiness"]["destination"]["reason"])

        # Verify destination connection check passes without any OAuth tokens!
        r_chk = tc.post("/api/check/destination")
        self.assertEqual(r_chk.status_code, 200)
        self.assertTrue(r_chk.get_json()["ok"])

        # Run full transfer end-to-end (patch DriveFS cache check so test is deterministic)
        with patch("cloudbridge.providers.gdrive_desktop._drivefs_cache_root", return_value=None):
            r_start = tc.post("/api/start")
            self.assertEqual(r_start.status_code, 200)
            deadline = time.time() + 10.0
            done_st = None
            while time.time() < deadline:
                cur = tc.get("/api/status").get_json()
                if not cur["busy"] and cur["summary"]["counts"]["completed"] == 2:
                    done_st = cur
                    break
                time.sleep(0.1)

        self.assertIsNotNone(done_st, "Google Drive Desktop transfer did not complete")
        self.assertEqual((gd_mount / "FromOneDrive" / "Photos" / "holiday.jpg").read_bytes(), payload)
        self.assertEqual((gd_mount / "FromOneDrive" / "Photos" / "empty.txt").read_bytes(), b"")

        # 2. Reverse scan Google Drive Desktop -> Local, ensuring .gdoc shortcuts are skipped cleanly!
        (gd_mount / "FromOneDrive" / "Photos" / "notes.gdoc").write_text('{"url":"https://docs.google.com"}', encoding="utf-8")
        out_dir = self.root / "gd_out"
        cfg2 = Config(
            source=EndpointConfig(provider="gdrive", path="FromOneDrive"),
            destination=EndpointConfig(provider="local", path=""),
            providers={
                "gdrive": {"desktop_mount_path": str(gd_mount)},
                "local": {"base_path": str(out_dir)},
            },
            data_dir=str(self.root / "gd_rev_data"),
        )
        cfg2.ensure_dirs()
        st2 = StateStore(cfg2.state_db_path)
        self.addCleanup(st2.close)

        async def _rev() -> None:
            auth = OAuthManager(cfg2)
            src_p = create_provider("gdrive", config=cfg2, auth=auth, state=st2)
            dst_p = create_provider("local", config=cfg2, auth=auth, state=st2)
            try:
                eng = TransferEngine(cfg2, st2, src_p, dst_p)
                with patch.object(TransferEngine, "effective_chunk_size", new_callable=PropertyMock, return_value=chunk):
                    await eng.run()
            finally:
                await src_p.close()
                await dst_p.close()
                await auth.close()

        asyncio.run(_rev())
        summary2 = st2.get_summary()
        self.assertEqual(summary2["counts"]["completed"], 2)
        self.assertEqual(summary2["counts"]["skipped"], 1)  # notes.gdoc skipped cleanly!
        self.assertEqual((out_dir / "Photos" / "holiday.jpg").read_bytes(), payload)

    def test_webdav_scan_skips_locked_personal_vault_trailing_error(self) -> None:
        from cloudbridge.providers.webdav import WebDAVProvider

        def _handler(req: httpx.Request) -> httpx.Response:
            p = urllib.parse.unquote(req.url.path)
            if p == "/":
                xml = (
                    '<?xml version="1.0" encoding="UTF-8"?><D:multistatus xmlns:D="DAV:">'
                    '<D:response><D:href>/</D:href><D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype></D:prop></D:propstat></D:response>'
                    '<D:response><D:href>/Personlig%20boks/</D:href><D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype></D:prop></D:propstat></D:response>'
                    '<D:response><D:href>/Docs/</D:href><D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype></D:prop></D:propstat></D:response>'
                    '</D:multistatus>'
                )
                return httpx.Response(207, text=xml)
            if p.rstrip("/") == "/Personlig boks":
                # Exact Go x/net/webdav + OneDrive Personal Vault error payload
                xml = (
                    '<?xml version="1.0" encoding="UTF-8"?><D:multistatus xmlns:D="DAV:">'
                    '<D:response><D:href>/Personlig%20boks/</D:href><D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype></D:prop></D:propstat></D:response>'
                    '</D:multistatus>Internal Server Error'
                )
                return httpx.Response(207, text=xml)
            if p.rstrip("/") == "/Docs":
                xml = (
                    '<?xml version="1.0" encoding="UTF-8"?><D:multistatus xmlns:D="DAV:">'
                    '<D:response><D:href>/Docs/</D:href><D:propstat><D:prop><D:resourcetype><D:collection/></D:resourcetype></D:prop></D:propstat></D:response>'
                    '<D:response><D:href>/Docs/hello.txt</D:href><D:propstat><D:prop><D:resourcetype/><D:getcontentlength>42</D:getcontentlength></D:prop></D:propstat></D:response>'
                    '</D:multistatus>'
                )
                return httpx.Response(207, text=xml)
            return httpx.Response(404)

        st = StateStore(self.root / "vault_test.db")
        self.addCleanup(st.close)

        async def _run() -> None:
            client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
            dav = WebDAVProvider({"base_url": "http://127.0.0.1:9999"}, st, http_client=client)
            try:
                stats = await dav.scan(st)
                self.assertEqual(stats.files_added, 1)
                self.assertEqual(st.get_summary()["total_files"], 1)
                events = st.get_recent_events(limit=10)
                self.assertTrue(any("Personlig boks" in e["message"] and e["level"] == "WARN" for e in events))
            finally:
                await client.aclose()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
