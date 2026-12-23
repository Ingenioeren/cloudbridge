"""Unified OAuth2 authentication and automatic token refresh for OneDrive, Google Drive, Dropbox & Box."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import http.server
import json
import os
import secrets
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import httpx

from .config import Config

GDRIVE_SCOPES = "https://www.googleapis.com/auth/drive"
GDRIVE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GDRIVE_TOKEN_URI = "https://oauth2.googleapis.com/token"

DROPBOX_AUTH_URI = "https://www.dropbox.com/oauth2/authorize"
DROPBOX_TOKEN_URI = "https://api.dropboxapi.com/oauth2/token"

BOX_AUTH_URI = "https://account.box.com/api/oauth2/authorize"
BOX_TOKEN_URI = "https://api.box.com/oauth2/token"

PCLOUD_AUTH_URI = "https://my.pcloud.com/oauth2/authorize"
PCLOUD_US_TOKEN_URI = "https://api.pcloud.com/oauth2_token"
PCLOUD_EU_TOKEN_URI = "https://eapi.pcloud.com/oauth2_token"


class AuthError(RuntimeError):
    """Raised when OAuth2 login or token refresh fails."""


class TokenStore:
    """Atomic JSON token store for all OAuth2 providers."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _read_all(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def _write_all(self, data: Dict[str, Any]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self, provider: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._read_all().get(provider)

    def set(self, provider: str, token_data: Dict[str, Any]) -> None:
        with self._lock:
            all_data = self._read_all()
            all_data[provider] = token_data
            self._write_all(all_data)

    def clear(self, provider: str) -> None:
        with self._lock:
            all_data = self._read_all()
            if provider in all_data:
                del all_data[provider]
                self._write_all(all_data)


class OAuthManager:
    """Handles interactive OAuth2 login and transparent async token refresh for all OAuth cloud providers."""

    def __init__(
        self,
        config: Config,
        token_store: Optional[TokenStore] = None,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.config = config
        self.tokens = token_store or TokenStore(config.token_store_path)
        self._owns_client = http_client is None
        self._client = http_client
        self._locks: Dict[str, asyncio.Lock] = {
            "onedrive": asyncio.Lock(),
            "gdrive": asyncio.Lock(),
            "dropbox": asyncio.Lock(),
            "box": asyncio.Lock(),
            "pcloud": asyncio.Lock(),
        }

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(30.0))
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def is_authenticated(self, provider: str) -> bool:
        tok = self.tokens.get(provider)
        return bool(tok and (tok.get("refresh_token") or tok.get("access_token")))

    # --- Generic Token Fetch + Auto-Refresh ---

    async def get_token(self, provider: str, force_refresh: bool = False) -> str:
        prov = provider.lower()
        tok = self.tokens.get(prov)
        if not tok:
            raise AuthError(f"Not logged in to {prov}. Run: python -m cloudbridge auth {prov}")

        if not force_refresh and tok.get("access_token") and time.time() < float(tok.get("expires_at", 0)) - 300:
            return tok["access_token"]

        lock = self._locks.setdefault(prov, asyncio.Lock())
        async with lock:
            tok = self.tokens.get(prov)
            if not tok:
                raise AuthError(f"Not logged in to {prov}.")
            if not force_refresh and tok.get("access_token") and time.time() < float(tok.get("expires_at", 0)) - 300:
                return tok["access_token"]

            refresh_token = tok.get("refresh_token")
            if not refresh_token:
                raise AuthError(f"{prov} token expired and no refresh_token is stored. Re-run: python -m cloudbridge auth {prov}")

            new_tok = await self._refresh_provider_token(prov, refresh_token, tok)
            self.tokens.set(prov, new_tok)
            return new_tok["access_token"]

    async def _refresh_provider_token(self, prov: str, refresh_token: str, old_tok: Dict[str, Any]) -> Dict[str, Any]:
        client = self._get_client()
        pcfg = self.config.provider_config(prov)

        if prov == "onedrive":
            tenant = pcfg.get("tenant") or "common"
            scope = old_tok.get("scope") or self._onedrive_scopes()
            resp = await client.post(
                f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": pcfg.get("client_id", ""),
                    "refresh_token": refresh_token,
                    "scope": scope,
                },
            )
        elif prov == "gdrive":
            resp = await client.post(
                GDRIVE_TOKEN_URI,
                data={
                    "grant_type": "refresh_token",
                    "client_id": pcfg.get("client_id", ""),
                    "client_secret": pcfg.get("client_secret", ""),
                    "refresh_token": refresh_token,
                },
            )
        elif prov == "dropbox":
            data = {
                "grant_type": "refresh_token",
                "client_id": pcfg.get("app_key", ""),
                "refresh_token": refresh_token,
            }
            if pcfg.get("app_secret"):
                data["client_secret"] = pcfg["app_secret"]
            resp = await client.post(DROPBOX_TOKEN_URI, data=data)
        elif prov == "box":
            resp = await client.post(
                BOX_TOKEN_URI,
                data={
                    "grant_type": "refresh_token",
                    "client_id": pcfg.get("client_id", ""),
                    "client_secret": pcfg.get("client_secret", ""),
                    "refresh_token": refresh_token,
                },
            )
        else:
            raise AuthError(f"OAuth refresh not supported for provider '{prov}'")

        if resp.status_code != 200:
            raise AuthError(f"{prov} token refresh failed ({resp.status_code}): {resp.text[:300]}")

        payload = resp.json()
        return {
            "access_token": payload["access_token"],
            "refresh_token": payload.get("refresh_token") or refresh_token,
            "expires_at": time.time() + int(payload.get("expires_in", 3600)),
            "scope": payload.get("scope", old_tok.get("scope", "")),
        }

    # --- Shared Localhost Loopback Browser OAuth2 Helper ---

    async def _run_loopback_oauth(
        self,
        *,
        provider_label: str,
        auth_base_url: str,
        token_url: str,
        auth_params_extra: Dict[str, str],
        token_data_extra: Dict[str, str],
        use_pkce: bool,
        on_url: Callable[[str], None],
        open_browser: bool = True,
        timeout_seconds: int = 300,
    ) -> Dict[str, Any]:
        state_nonce = secrets.token_urlsafe(24)
        code_verifier = secrets.token_urlsafe(64) if use_pkce else None

        result_holder: Dict[str, Optional[str]] = {"code": None, "error": None, "state": None}
        done_event = threading.Event()

        class CallbackHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urllib.parse.urlparse(self.path)
                params = urllib.parse.parse_qs(parsed.query)
                result_holder["code"] = (params.get("code") or [None])[0]
                result_holder["error"] = (params.get("error") or [None])[0]
                result_holder["state"] = (params.get("state") or [None])[0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                if result_holder["error"]:
                    body = f"<h2>Authentication failed: {result_holder['error']}</h2><p>You may close this tab.</p>"
                else:
                    body = (
                        f"<h2>CloudBridge connected to {provider_label}!</h2>"
                        "<p>You can close this browser tab and return to your terminal.</p>"
                    )
                self.wfile.write(body.encode("utf-8"))
                done_event.set()

            def log_message(self, format: str, *args: Any) -> None:
                return

        # Fixed localhost port 53682 (fallback to ephemeral if busy) — convenient for Dropbox/Box redirect URI registration!
        try:
            server = http.server.HTTPServer(("127.0.0.1", 53682), CallbackHandler)
        except OSError:
            server = http.server.HTTPServer(("127.0.0.1", 0), CallbackHandler)

        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/callback"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            params: Dict[str, str] = {
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "state": state_nonce,
                **auth_params_extra,
            }
            if code_verifier:
                digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
                params["code_challenge"] = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
                params["code_challenge_method"] = "S256"

            auth_url = f"{auth_base_url}?{urllib.parse.urlencode(params)}"
            on_url(auth_url)
            if open_browser:
                webbrowser.open(auth_url)

            deadline = time.time() + timeout_seconds
            while not done_event.is_set() and time.time() < deadline:
                await asyncio.sleep(0.25)

            if not done_event.is_set():
                raise AuthError(f"{provider_label} login timed out waiting for browser callback.")
            if result_holder["error"]:
                raise AuthError(f"{provider_label} login rejected: {result_holder['error']}")
            if result_holder["state"] != state_nonce:
                raise AuthError(f"OAuth state mismatch during {provider_label} login.")
            code = result_holder["code"]
            if not code:
                raise AuthError(f"No authorization code received from {provider_label}.")

            token_data: Dict[str, str] = {
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
                **token_data_extra,
            }
            if code_verifier:
                token_data["code_verifier"] = code_verifier

            resp = await self._get_client().post(token_url, data=token_data)
            if resp.status_code != 200:
                raise AuthError(f"{provider_label} token exchange failed ({resp.status_code}): {resp.text[:400]}")
            return resp.json()
        finally:
            server.shutdown()
            server.server_close()

    # --- OneDrive Device Code Login ---

    def _onedrive_scopes(self, read_write: Optional[bool] = None) -> str:
        need_write = (self.config.destination.provider == "onedrive") if read_write is None else read_write
        perm = "Files.ReadWrite" if need_write else "Files.Read"
        return f"{perm} offline_access User.Read"

    async def login_onedrive(
        self,
        on_prompt: Callable[[str, str, str], None],
        read_write: Optional[bool] = None,
    ) -> Dict[str, Any]:
        pcfg = self.config.provider_config("onedrive")
        client_id = pcfg.get("client_id", "")
        tenant = pcfg.get("tenant") or "common"
        if not client_id:
            raise AuthError("Missing providers.onedrive.client_id in config.yaml (see README.md).")

        scopes = self._onedrive_scopes(read_write)
        base = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0"
        client = self._get_client()

        resp = await client.post(f"{base}/devicecode", data={"client_id": client_id, "scope": scopes})
        if resp.status_code != 200:
            raise AuthError(f"OneDrive device code request failed ({resp.status_code}): {resp.text[:300]}")
        dc = resp.json()
        on_prompt(
            dc["user_code"],
            dc["verification_uri"],
            dc.get("message", f"Open {dc['verification_uri']} and enter code {dc['user_code']}"),
        )

        interval = int(dc.get("interval", 5))
        expires_at = time.time() + int(dc.get("expires_in", 900))
        while time.time() < expires_at:
            await asyncio.sleep(interval)
            poll = await client.post(
                f"{base}/token",
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "client_id": client_id,
                    "device_code": dc["device_code"],
                },
            )
            payload = poll.json()
            if poll.status_code == 200 and "access_token" in payload:
                token_data = {
                    "access_token": payload["access_token"],
                    "refresh_token": payload.get("refresh_token", ""),
                    "expires_at": time.time() + int(payload.get("expires_in", 3600)),
                    "scope": payload.get("scope", scopes),
                }
                self.tokens.set("onedrive", token_data)
                return token_data
            err = payload.get("error", "")
            if err == "authorization_pending":
                continue
            if err == "slow_down":
                interval += 5
                continue
            raise AuthError(f"OneDrive login failed: {err} - {payload.get('error_description', '')}")

        raise AuthError("OneDrive login timed out.")

    # --- Google Drive Login ---

    async def login_gdrive(self, on_url: Callable[[str], None], open_browser: bool = True) -> Dict[str, Any]:
        pcfg = self.config.provider_config("gdrive")
        cid, csec = pcfg.get("client_id", ""), pcfg.get("client_secret", "")
        if not cid or not csec:
            raise AuthError("Missing Google Drive OAuth credentials (credentials.json or client_id/client_secret).")

        payload = await self._run_loopback_oauth(
            provider_label="Google Drive",
            auth_base_url=GDRIVE_AUTH_URI,
            token_url=GDRIVE_TOKEN_URI,
            auth_params_extra={
                "client_id": cid,
                "scope": GDRIVE_SCOPES,
                "access_type": "offline",
                "prompt": "consent",
            },
            token_data_extra={"client_id": cid, "client_secret": csec},
            use_pkce=True,
            on_url=on_url,
            open_browser=open_browser,
        )
        token_data = {
            "access_token": payload["access_token"],
            "refresh_token": payload.get("refresh_token", ""),
            "expires_at": time.time() + int(payload.get("expires_in", 3600)),
            "scope": payload.get("scope", GDRIVE_SCOPES),
        }
        self.tokens.set("gdrive", token_data)
        return token_data

    # --- Dropbox Login (OAuth2 + PKCE) ---

    async def login_dropbox(self, on_url: Callable[[str], None], open_browser: bool = True) -> Dict[str, Any]:
        pcfg = self.config.provider_config("dropbox")
        app_key = pcfg.get("app_key", "")
        app_secret = pcfg.get("app_secret", "")
        if not app_key:
            raise AuthError("Missing providers.dropbox.app_key in config.yaml (register Redirect URI http://127.0.0.1:53682/callback).")

        token_extra = {"client_id": app_key}
        if app_secret:
            token_extra["client_secret"] = app_secret

        payload = await self._run_loopback_oauth(
            provider_label="Dropbox",
            auth_base_url=DROPBOX_AUTH_URI,
            token_url=DROPBOX_TOKEN_URI,
            auth_params_extra={"client_id": app_key, "token_access_type": "offline"},
            token_data_extra=token_extra,
            use_pkce=True,
            on_url=on_url,
            open_browser=open_browser,
        )
        token_data = {
            "access_token": payload["access_token"],
            "refresh_token": payload.get("refresh_token", ""),
            "expires_at": time.time() + int(payload.get("expires_in", 14400)),
            "scope": payload.get("scope", ""),
        }
        self.tokens.set("dropbox", token_data)
        return token_data

    # --- Box Login (OAuth2) ---

    async def login_box(self, on_url: Callable[[str], None], open_browser: bool = True) -> Dict[str, Any]:
        pcfg = self.config.provider_config("box")
        cid, csec = pcfg.get("client_id", ""), pcfg.get("client_secret", "")
        if not cid or not csec:
            raise AuthError("Missing providers.box.client_id / client_secret in config.yaml (register Redirect URI http://127.0.0.1:53682/callback).")

        payload = await self._run_loopback_oauth(
            provider_label="Box",
            auth_base_url=BOX_AUTH_URI,
            token_url=BOX_TOKEN_URI,
            auth_params_extra={"client_id": cid},
            token_data_extra={"client_id": cid, "client_secret": csec},
            use_pkce=False,
            on_url=on_url,
            open_browser=open_browser,
        )
        token_data = {
            "access_token": payload["access_token"],
            "refresh_token": payload.get("refresh_token", ""),
            "expires_at": time.time() + int(payload.get("expires_in", 3600)),
            "scope": "",
        }
        self.tokens.set("box", token_data)
        return token_data

    # --- pCloud Login (OAuth2 — US & EU regions) ---

    async def login_pcloud(self, on_url: Callable[[str], None], open_browser: bool = True) -> Dict[str, Any]:
        pcfg = self.config.provider_config("pcloud")
        cid, csec = pcfg.get("client_id", ""), pcfg.get("client_secret", "")
        region = str(pcfg.get("region", "us")).lower().strip()
        if not cid or not csec:
            raise AuthError("Missing providers.pcloud.client_id / client_secret (register Redirect URI http://127.0.0.1:53682/callback).")

        token_url = PCLOUD_EU_TOKEN_URI if region == "eu" else PCLOUD_US_TOKEN_URI
        payload = await self._run_loopback_oauth(
            provider_label="pCloud",
            auth_base_url=PCLOUD_AUTH_URI,
            token_url=token_url,
            auth_params_extra={"client_id": cid},
            token_data_extra={"client_id": cid, "client_secret": csec},
            use_pkce=False,
            on_url=on_url,
            open_browser=open_browser,
        )
        if "access_token" not in payload:
            raise AuthError(f"pCloud OAuth token response missing access_token: {payload}")
        loc_id = payload.get("locationid")
        detected_region = "eu" if loc_id == 2 else ("us" if loc_id == 1 else region)
        token_data = {
            "access_token": payload["access_token"],
            "refresh_token": "",  # pCloud OAuth tokens are long-lived until revoked
            "expires_at": time.time() + 10 * 365 * 86400,
            "region": detected_region,
        }
        self.tokens.set("pcloud", token_data)
        return token_data
