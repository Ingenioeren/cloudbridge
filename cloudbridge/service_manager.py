"""Live interactive service controller managing config, OAuth logins, scans, and transfers from one process."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__
from .auth import AuthError, OAuthManager
from .autostart import AutoStartManager
from .config import Config, EndpointConfig, SUPPORTED_PROVIDERS
from .engine import TransferEngine
from .providers import OAUTH_PROVIDERS, RCLONE_POWERED_PROVIDERS, create_provider, list_providers
from .providers.gdrive_desktop import detect_gdrive_desktop_mounts
from .rclone_runtime import EASY_OAUTH_BACKENDS, RcloneRuntime
from .state import StateStore

logger = logging.getLogger("cloudbridge")

SECRET_FIELDS = {
    "gdrive": ("client_secret",),
    "dropbox": ("app_secret",),
    "box": ("client_secret",),
    "pcloud": ("client_secret",),
    "protondrive": ("password", "mailbox_password"),
    "jottacloud": ("login_token",),
    "mega": ("password",),
    "icloud": ("password", "trust_token"),
    "s3": ("secret_access_key",),
    "webdav": ("password",),
}


class ServiceController:
    """Thread-safe controller backing the Web UI and unified local service mode.

    Owns a dedicated background asyncio event loop so the Flask UI can:
      - Read/save config.yaml & upload Google credentials.json live
      - Start interactive OAuth flows (Device Code / Browser PKCE) and report live login state
      - Test source & destination connections
      - Start/stop scans and transfers cleanly without restarting the app
      - Install/manage the Windows background startup task
    """

    def __init__(self, config_path: str | Path) -> None:
        self.config_path = Path(config_path).resolve()
        self._lock = threading.RLock()

        if self.config_path.exists():
            self.config = Config.load(self.config_path)
        else:
            self.config = Config()
            self.config.save(self.config_path)

        self._resolve_relative_paths()
        self.config.ensure_dirs()
        self.state = StateStore(self.config.state_db_path)
        self.autostart = AutoStartManager(self.config_path)
        self.rclone_runtime = RcloneRuntime(self.config.data_dir)
        self._rclone_status_cache: Optional[Dict[str, Any]] = None
        self._rclone_status_at: float = 0.0
        self._gdrive_mounts_cache: Optional[List[Dict[str, str]]] = None
        self._gdrive_mounts_at: float = 0.0

        # Dedicated asyncio loop thread for async OAuth, connection checks, scans, and transfers
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._run_loop, name="cloudbridge-async", daemon=True)
        self._loop_thread.start()

        # Active transfer / scan runtime references
        self._active_engine: Optional[TransferEngine] = None
        self._active_task: Optional[asyncio.Future[Any]] = None
        self._active_mode: Optional[str] = None  # "scan" | "run" | None

        # Active OAuth session state per provider (for live UI polling)
        self._auth_sessions: Dict[str, Dict[str, Any]] = {}
        # Cached connection check results
        self._connection_status: Dict[str, Dict[str, Any]] = {}

    def _resolve_relative_paths(self) -> None:
        base = self.config_path.parent
        for attr in ("data_dir", "state_db_path", "token_store_path"):
            raw = getattr(self.config, attr, "")
            if raw and not Path(raw).is_absolute():
                setattr(self.config, attr, str((base / raw).resolve()))

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def shutdown(self) -> None:
        self.stop_transfer()
        # Give active task a moment to checkpoint
        if self._active_task is not None:
            try:
                self._active_task.result(timeout=5.0)
            except Exception:
                pass
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._loop_thread.join(timeout=3.0)
        self.state.close()

    @property
    def is_busy(self) -> bool:
        with self._lock:
            return self._active_task is not None and not self._active_task.done()

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return bool(self._active_engine and self._active_engine.is_paused)

    # --- Configuration Management (with secret masking) ---

    def get_public_config(self) -> Dict[str, Any]:
        with self._lock:
            cfg = self.config
            safe_providers: Dict[str, Dict[str, Any]] = {}
            for pkey, pvals in cfg.providers.items():
                masked = dict(pvals)
                for sfield in SECRET_FIELDS.get(pkey, ()):
                    val = str(masked.get(sfield, "") or "")
                    masked[f"has_{sfield}"] = bool(val)
                    masked[sfield] = ""  # Never echo raw secrets back to the browser
                safe_providers[pkey] = masked

            mgr = OAuthManager(cfg)
            gd_desktop_ok = self._is_gdrive_desktop_ready()
            auth_connected = {
                p: (
                    mgr.is_authenticated(p)
                    or self.rclone_runtime.has_managed_remote(p)
                    or (p == "gdrive" and gd_desktop_ok)
                )
                for p in OAUTH_PROVIDERS
            }

            return {
                "config_path": str(self.config_path),
                "source": {"provider": cfg.source.provider, "path": cfg.source.path},
                "destination": {"provider": cfg.destination.provider, "path": cfg.destination.path},
                "providers": safe_providers,
                "chunk_size_mb": cfg.chunk_size_mb,
                "concurrency": cfg.concurrency,
                "max_bandwidth_mbps": cfg.max_bandwidth_mbps,
                "verify_existing_on_dest": cfg.verify_existing_on_dest,
                "daily_upload_limit_gb": cfg.daily_upload_limit_gb,
                "max_retries": cfg.max_retries,
                "skip_patterns": list(cfg.skip_patterns),
                "dashboard_host": cfg.dashboard_host,
                "dashboard_port": cfg.dashboard_port,
                "auth_connected": auth_connected,
                "gdrive_desktop_active": gd_desktop_ok,
                "gdrive_desktop_mounts": self.get_gdrive_desktop_mounts(),
                "provider_catalog": [
                    {
                        "key": cls.provider_type,
                        "name": cls.display_name,
                        "auth_mode": cls.auth_mode,
                        "description": cls.description,
                        "resumable_chunks": cls.supports_resumable_chunks,
                        "uses_rclone": cls.provider_type in RCLONE_POWERED_PROVIDERS,
                    }
                    for cls in list_providers()
                ],
                "rclone": self.get_rclone_status(),
            }

    def get_rclone_status(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        if not force_refresh and self._rclone_status_cache is not None and (time.time() - self._rclone_status_at) < 20.0:
            return dict(self._rclone_status_cache)
        st = self.rclone_runtime.status()
        st["user_remotes"] = self.rclone_runtime.list_user_remotes() if st.get("installed") else []
        self._rclone_status_cache = st
        self._rclone_status_at = time.time()
        return dict(st)

    def install_rclone_engine(self) -> Dict[str, Any]:
        self.state.add_event("INFO", "Installing CloudBridge Sync Engine...")
        st = self.rclone_runtime.install()
        st["user_remotes"] = self.rclone_runtime.list_user_remotes()
        self._rclone_status_cache = st
        self._rclone_status_at = time.time()
        self.state.add_event("INFO", "CloudBridge Sync Engine installed and ready.")
        return dict(st)

    def get_gdrive_desktop_mounts(self, *, force_refresh: bool = False) -> List[Dict[str, str]]:
        if not force_refresh and self._gdrive_mounts_cache is not None and (time.time() - self._gdrive_mounts_at) < 15.0:
            return list(self._gdrive_mounts_cache)
        mounts = detect_gdrive_desktop_mounts()
        self._gdrive_mounts_cache = mounts
        self._gdrive_mounts_at = time.time()
        return list(mounts)

    def _is_gdrive_desktop_ready(self) -> bool:
        mp = str(self.config.provider_config("gdrive").get("desktop_mount_path", "")).strip()
        if not mp:
            return False
        try:
            return Path(mp).exists() and Path(mp).is_dir()
        except OSError:
            return False

    def enable_gdrive_desktop(self, mount_path: str) -> Dict[str, Any]:
        mp = str(mount_path or "").strip()
        if not mp:
            mounts = self.get_gdrive_desktop_mounts(force_refresh=True)
            if not mounts:
                raise ValueError(
                    "Google Drive for Desktop was not detected. Install or open Google Drive for Desktop first."
                )
            mp = mounts[0]["path"]
        p = Path(mp)
        if not p.exists() or not p.is_dir():
            raise ValueError(f"Google Drive Desktop folder not found: {mp}")
        with self._lock:
            if self.is_busy:
                raise RuntimeError("Pause/stop the active transfer before changing Google Drive settings.")
            self.config.providers["gdrive"]["desktop_mount_path"] = str(p)
            self.config.verify_existing_on_dest = True
            self.config.save(self.config_path)
            self.config = Config.load(self.config_path)
            self._resolve_relative_paths()
            self.config.ensure_dirs()
            self.state.add_event("INFO", f"Connected Google Drive via Google Drive for Desktop ({p}) — 0 API keys.")
            return self.get_public_config()

    def _provider_readiness(self, pkey: str, mgr: OAuthManager) -> Dict[str, Any]:
        """Return clear human-readable readiness status for guided onboarding."""
        p = self.config.provider_config(pkey)
        if pkey == "gdrive":
            mp = str(p.get("desktop_mount_path", "")).strip()
            if mp:
                if Path(mp).exists() and Path(mp).is_dir():
                    return {"ready": True, "reason": f"Google Drive Desktop ({mp}) — 0 API keys"}
                return {"ready": False, "reason": f"Google Drive Desktop folder missing: {mp}"}
            if mgr.is_authenticated("gdrive") or self.rclone_runtime.has_managed_remote("gdrive"):
                return {"ready": True, "reason": "Connected & ready"}
            if p.get("client_id") and p.get("client_secret"):
                return {"ready": False, "reason": "Click Connect Google Drive (API)"}
            mounts = self.get_gdrive_desktop_mounts()
            if mounts:
                return {"ready": False, "reason": f"Click 'Use {mounts[0]['label']}' (No API keys!)"}
            return {"ready": False, "reason": "Use Google Drive for Desktop (0 API keys) or upload credentials.json"}
        if pkey in EASY_OAUTH_BACKENDS:
            if mgr.is_authenticated(pkey) or self.rclone_runtime.has_managed_remote(pkey):
                return {"ready": True, "reason": "Connected & ready"}
            nice = {
                "onedrive": "Microsoft OneDrive",
                "gdrive": "Google Drive",
                "dropbox": "Dropbox",
                "box": "Box",
                "pcloud": "pCloud",
            }.get(pkey, pkey)
            return {"ready": False, "reason": f"Click 1-Click Sign In to {nice}"}
        if pkey in RCLONE_POWERED_PROVIDERS:
            rc = self.get_rclone_status()
            if not rc.get("installed"):
                return {"ready": False, "reason": "Click Download & Install Engine (one-time)"}
            if pkey == "protondrive":
                if not p.get("username") or not p.get("password"):
                    return {"ready": False, "reason": "Enter Proton email & password"}
                return {"ready": True, "reason": "Credentials saved"}
            if pkey == "jottacloud":
                has_conf = self.rclone_runtime.config_file.exists() and "[cb_jottacloud]" in self.rclone_runtime.config_file.read_text(encoding="utf-8", errors="ignore")
                if not p.get("login_token") and not has_conf:
                    return {"ready": False, "reason": "Paste Jottacloud Personal Login Token"}
                return {"ready": True, "reason": "Token configured"}
            if pkey == "mega":
                if not p.get("username") or not p.get("password"):
                    return {"ready": False, "reason": "Enter MEGA email & password"}
                return {"ready": True, "reason": "Credentials saved"}
            if pkey == "icloud":
                if not p.get("apple_id") or not p.get("password"):
                    return {"ready": False, "reason": "Enter Apple ID & password"}
                return {"ready": True, "reason": "Credentials saved"}
            if pkey == "rclone":
                if not p.get("remote_name") and not p.get("backend_type"):
                    return {"ready": False, "reason": "Choose a saved remote or backend type"}
                return {"ready": True, "reason": "Remote configured"}
        if pkey == "s3":
            if not p.get("bucket") or not p.get("access_key_id") or not p.get("secret_access_key"):
                return {"ready": False, "reason": "Enter S3 bucket, access key & secret"}
            return {"ready": True, "reason": "Credentials saved"}
        if pkey == "webdav":
            if not p.get("base_url"):
                return {"ready": False, "reason": "Enter WebDAV Base URL"}
            return {"ready": True, "reason": "URL configured"}
        if pkey == "local":
            if not p.get("base_path"):
                return {"ready": False, "reason": "Enter local folder or drive path"}
            return {"ready": True, "reason": "Folder path set"}
        return {"ready": True, "reason": "Ready"}

    def update_config(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            if self.is_busy:
                raise RuntimeError("Pause/stop the active transfer before changing provider settings.")

            cfg = self.config
            if "source" in payload and isinstance(payload["source"], dict):
                prov = str(payload["source"].get("provider", cfg.source.provider)).lower().strip()
                if prov not in SUPPORTED_PROVIDERS:
                    raise ValueError(f"Unsupported source provider: {prov}")
                cfg.source = EndpointConfig(provider=prov, path=str(payload["source"].get("path", "")).strip())

            if "destination" in payload and isinstance(payload["destination"], dict):
                prov = str(payload["destination"].get("provider", cfg.destination.provider)).lower().strip()
                if prov not in SUPPORTED_PROVIDERS:
                    raise ValueError(f"Unsupported destination provider: {prov}")
                cfg.destination = EndpointConfig(
                    provider=prov, path=str(payload["destination"].get("path", "")).strip()
                )

            if "providers" in payload and isinstance(payload["providers"], dict):
                for pkey, pvals in payload["providers"].items():
                    if pkey not in cfg.providers or not isinstance(pvals, dict):
                        continue
                    for field_name, val in pvals.items():
                        if field_name.startswith("has_"):
                            continue
                        # Preserve existing secret if UI sent blank string
                        if field_name in SECRET_FIELDS.get(pkey, ()) and not str(val or "").strip():
                            continue
                        cfg.providers[pkey][field_name] = str(val).strip() if isinstance(val, str) else val

            if "chunk_size_mb" in payload:
                cfg.chunk_size_mb = max(1, min(128, int(payload["chunk_size_mb"])))
            if "concurrency" in payload:
                cfg.concurrency = max(1, min(16, int(payload["concurrency"])))
            if "max_bandwidth_mbps" in payload:
                cfg.max_bandwidth_mbps = max(0.0, float(payload["max_bandwidth_mbps"]))
            if "verify_existing_on_dest" in payload:
                cfg.verify_existing_on_dest = bool(payload["verify_existing_on_dest"])
            if "daily_upload_limit_gb" in payload:
                cfg.daily_upload_limit_gb = max(0.0, float(payload["daily_upload_limit_gb"]))
            if "max_retries" in payload:
                cfg.max_retries = max(1, min(50, int(payload["max_retries"])))
            if "skip_patterns" in payload and isinstance(payload["skip_patterns"], list):
                cfg.skip_patterns = [str(x).strip() for x in payload["skip_patterns"] if str(x).strip()]

            # Persist and reload cleanly
            cfg.save(self.config_path)
            self.config = Config.load(self.config_path)
            self._resolve_relative_paths()
            self.config.ensure_dirs()
            self.state.set_meta("source_provider", self.config.source.provider)
            self.state.set_meta("dest_provider", self.config.destination.provider)
            self.state.add_event(
                "INFO",
                f"Saved configuration ({self.config.source.provider} -> {self.config.destination.provider}).",
            )
            return self.get_public_config()

    def import_google_credentials_json(self, raw_text: str) -> Dict[str, Any]:
        """Parse uploaded/pasted Google OAuth credentials.json, save file, and populate config."""
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON file: {exc}") from exc

        section = data.get("installed") or data.get("web") or data
        client_id = str(section.get("client_id", "")).strip()
        client_secret = str(section.get("client_secret", "")).strip()
        if not client_id or not client_secret:
            raise ValueError("JSON must contain 'client_id' and 'client_secret' (Google OAuth Desktop credentials).")

        creds_dest = self.config_path.parent / "credentials.json"
        creds_dest.write_text(json.dumps(data, indent=2), encoding="utf-8")

        with self._lock:
            self.config.providers["gdrive"]["desktop_mount_path"] = ""
            self.config.providers["gdrive"]["credentials_file"] = str(creds_dest.name)
            self.config.providers["gdrive"]["client_id"] = client_id
            self.config.providers["gdrive"]["client_secret"] = client_secret
            self.config.save(self.config_path)
            self.state.add_event("INFO", "Imported Google Drive credentials.json successfully.")
            return self.get_public_config()

    # --- Interactive OAuth Flows (triggered from Web UI) ---

    def _has_custom_oauth_creds(self, prov: str) -> bool:
        p = self.config.provider_config(prov)
        if prov == "onedrive":
            return bool(p.get("client_id"))
        if prov == "dropbox":
            return bool(p.get("app_key"))
        if prov in ("gdrive", "box", "pcloud"):
            return bool(p.get("client_id") and p.get("client_secret"))
        return False

    def start_oauth(self, provider: str, *, read_write: Optional[bool] = None, mode: str = "auto") -> Dict[str, Any]:
        prov = provider.lower().strip()
        if prov not in OAUTH_PROVIDERS:
            raise ValueError(f"Provider '{prov}' does not use OAuth login.")

        use_easy = mode == "easy" or (mode == "auto" and prov in EASY_OAUTH_BACKENDS and not self._has_custom_oauth_creds(prov))
        # Kill any previous hanging rclone authorize process before starting a new login
        self.rclone_runtime.cancel_active_oauth()

        with self._lock:
            session_state: Dict[str, Any] = {
                "provider": prov,
                "mode": "easy" if use_easy else "custom",
                "status": "starting",
                "user_code": None,
                "verification_uri": None,
                "auth_url": None,
                "message": (
                    f"Preparing 1-Click {prov} login (downloading engine if needed, then opening browser)..."
                    if use_easy
                    else f"Starting {prov} authentication..."
                ),
                "error": None,
                "account": None,
                "updated_at": time.time(),
            }
            self._auth_sessions[prov] = session_state

        ready_event = threading.Event()

        async def _flow() -> None:
            mgr = OAuthManager(self.config)
            p = None
            try:
                if use_easy:
                    # Clear any stale native token so create_provider routes to the fresh 1-click managed remote
                    mgr.tokens.clear(prov)

                    def on_easy_url(url: str) -> None:
                        with self._lock:
                            session_state.update(
                                status="awaiting_user",
                                auth_url=url,
                                message=f"Sign-in opened in your browser! Log in with your personal {prov} account and click Accept.",
                                updated_at=time.time(),
                            )
                        ready_event.set()

                    extra = {"region": str(self.config.provider_config("pcloud").get("region", "us"))} if prov == "pcloud" else None
                    await asyncio.to_thread(
                        self.rclone_runtime.authorize_easy_oauth,
                        prov,
                        on_auth_url=on_easy_url,
                        extra_opts=extra,
                    )
                    self._rclone_status_cache = None
                elif prov == "onedrive":
                    def on_prompt(code: str, uri: str, msg: str) -> None:
                        with self._lock:
                            session_state.update(
                                status="awaiting_user",
                                user_code=code,
                                verification_uri=uri,
                                message=msg,
                                updated_at=time.time(),
                            )
                        ready_event.set()

                    await mgr.login_onedrive(on_prompt, read_write=read_write)
                else:
                    def on_url(url: str) -> None:
                        with self._lock:
                            session_state.update(
                                status="awaiting_user",
                                auth_url=url,
                                message=f"Click the authorization link to connect {prov}.",
                                updated_at=time.time(),
                            )
                        ready_event.set()

                    if prov == "gdrive":
                        await mgr.login_gdrive(on_url, open_browser=False)
                    elif prov == "dropbox":
                        await mgr.login_dropbox(on_url, open_browser=False)
                    elif prov == "box":
                        await mgr.login_box(on_url, open_browser=False)
                    elif prov == "pcloud":
                        await mgr.login_pcloud(on_url, open_browser=False)

                # Verify account right after OAuth succeeds
                p = create_provider(prov, config=self.config, auth=mgr, state=self.state)
                info = await p.check_connection()
                with self._lock:
                    session_state.update(
                        status="connected",
                        account=info.get("account"),
                        message=f"Connected to {info['provider']} ({info['account']})!",
                        updated_at=time.time(),
                    )
                    self._connection_status[prov] = {"ok": True, **info}
                self.state.add_event("INFO", f"Connected {info['provider']} account: {info['account']}")
            except Exception as exc:
                with self._lock:
                    session_state.update(status="error", error=str(exc), message=str(exc), updated_at=time.time())
                self.state.add_event("ERROR", f"{prov} sign-in failed: {exc}")
                ready_event.set()
            finally:
                if p:
                    await p.close()
                await mgr.close()

        asyncio.run_coroutine_threadsafe(_flow(), self._loop)
        ready_event.wait(timeout=8.0)
        with self._lock:
            return dict(session_state)

    def get_auth_status(self, provider: str) -> Dict[str, Any]:
        prov = provider.lower().strip()
        mgr = OAuthManager(self.config)
        with self._lock:
            sess = dict(self._auth_sessions.get(prov) or {})
        connected = (
            mgr.is_authenticated(prov)
            or self.rclone_runtime.has_managed_remote(prov)
            or (prov == "gdrive" and self._is_gdrive_desktop_ready())
        )
        if not sess:
            return {
                "provider": prov,
                "status": "connected" if connected else "disconnected",
                "connected": connected,
            }
        sess["connected"] = connected
        return sess

    def disconnect_oauth(self, provider: str) -> Dict[str, Any]:
        prov = provider.lower().strip()
        mgr = OAuthManager(self.config)
        mgr.tokens.clear(prov)
        self.rclone_runtime.remove_managed_remote(prov)
        with self._lock:
            if prov == "gdrive" and self.config.providers["gdrive"].get("desktop_mount_path"):
                self.config.providers["gdrive"]["desktop_mount_path"] = ""
                self.config.save(self.config_path)
            self._auth_sessions.pop(prov, None)
            self._connection_status.pop(prov, None)
        self.state.add_event("INFO", f"Disconnected {prov} account.")
        return {"ok": True, "provider": prov, "connected": False}

    # --- Connection Verification ---

    def check_single_connection(self, role: str) -> Dict[str, Any]:
        """Verify connectivity for just 'source' or 'destination' (used step-by-step in Guided Wizard)."""
        role_key = role.lower().strip()
        if role_key not in ("source", "destination"):
            raise ValueError("Role must be 'source' or 'destination'.")
        prov_type = self.config.source.provider if role_key == "source" else self.config.destination.provider

        async def _check_one() -> Dict[str, Any]:
            mgr = OAuthManager(self.config)
            prov = create_provider(prov_type, config=self.config, auth=mgr, state=self.state)
            try:
                info = await prov.check_connection()
                return {"ok": True, "role": role_key, "key": prov.provider_type, **info}
            except Exception as exc:
                return {
                    "ok": False,
                    "role": role_key,
                    "key": prov.provider_type,
                    "provider": prov.display_name,
                    "error": str(exc),
                }
            finally:
                await prov.close()
                await mgr.close()

        fut = asyncio.run_coroutine_threadsafe(_check_one(), self._loop)
        result = fut.result(timeout=30.0)
        with self._lock:
            self._connection_status[role_key] = result
        return result

    def check_connections(self) -> Dict[str, Any]:
        async def _check() -> Dict[str, Any]:
            mgr = OAuthManager(self.config)
            src = create_provider(self.config.source.provider, config=self.config, auth=mgr, state=self.state)
            dst = create_provider(self.config.destination.provider, config=self.config, auth=mgr, state=self.state)
            out: Dict[str, Any] = {}
            try:
                for role, prov in (("source", src), ("destination", dst)):
                    try:
                        info = await prov.check_connection()
                        out[role] = {"ok": True, "key": prov.provider_type, **info}
                    except Exception as exc:
                        out[role] = {
                            "ok": False,
                            "key": prov.provider_type,
                            "provider": prov.display_name,
                            "error": str(exc),
                        }
            finally:
                await src.close()
                await dst.close()
                await mgr.close()
            return out

        fut = asyncio.run_coroutine_threadsafe(_check(), self._loop)
        result = fut.result(timeout=30.0)
        with self._lock:
            self._connection_status["source"] = result["source"]
            self._connection_status["destination"] = result["destination"]
        return result

    # --- Transfer & Scan Lifecycle ---

    def start_scan(self, *, full_rescan: bool = False) -> Dict[str, Any]:
        with self._lock:
            if self.is_busy:
                raise RuntimeError("A scan or transfer is already running.")
            self._active_mode = "scan"

        async def _scan_job() -> None:
            mgr = OAuthManager(self.config)
            src = create_provider(self.config.source.provider, config=self.config, auth=mgr, state=self.state)
            dst = create_provider(self.config.destination.provider, config=self.config, auth=mgr, state=self.state)
            engine = TransferEngine(self.config, self.state, src, dst)
            with self._lock:
                self._active_engine = engine
            try:
                await engine.scan_only(full_rescan=full_rescan)
            except Exception as exc:
                logger.exception("Scan failed")
                self.state.set_meta("engine_state", "failed")
                self.state.set_meta("status_message", f"Scan error: {exc}")
                self.state.add_event("ERROR", f"Scan failed: {exc}")
            finally:
                await src.close()
                await dst.close()
                await mgr.close()
                with self._lock:
                    self._active_engine = None
                    self._active_mode = None

        with self._lock:
            self._active_task = asyncio.run_coroutine_threadsafe(_scan_job(), self._loop)
        return {"ok": True, "mode": "scan"}

    def start_transfer(self, *, skip_scan: bool = False) -> Dict[str, Any]:
        with self._lock:
            if self.is_busy:
                if self._active_engine and self._active_engine.is_paused:
                    self._active_engine.resume()
                    return {"ok": True, "mode": "run", "resumed": True}
                raise RuntimeError("A transfer or scan is already running.")
            self._active_mode = "run"

        async def _run_job() -> None:
            mgr = OAuthManager(self.config)
            src = create_provider(self.config.source.provider, config=self.config, auth=mgr, state=self.state)
            dst = create_provider(self.config.destination.provider, config=self.config, auth=mgr, state=self.state)
            engine = TransferEngine(self.config, self.state, src, dst)
            with self._lock:
                self._active_engine = engine
            try:
                await engine.run(skip_initial_scan=skip_scan, watch_mode=False)
            except Exception as exc:
                logger.exception("Transfer run failed")
                self.state.set_meta("engine_state", "failed")
                self.state.set_meta("status_message", f"Transfer error: {exc}")
                self.state.add_event("ERROR", f"Transfer failed: {exc}")
            finally:
                await src.close()
                await dst.close()
                await mgr.close()
                with self._lock:
                    self._active_engine = None
                    self._active_mode = None

        with self._lock:
            self._active_task = asyncio.run_coroutine_threadsafe(_run_job(), self._loop)
        return {"ok": True, "mode": "run"}

    def pause_transfer(self) -> None:
        with self._lock:
            if self._active_engine:
                self._active_engine.pause()

    def resume_transfer(self) -> None:
        with self._lock:
            if self._active_engine:
                self._active_engine.resume()

    def stop_transfer(self) -> None:
        with self._lock:
            if self._active_engine:
                self._active_engine.stop()

    def request_rescan(self) -> Dict[str, Any]:
        with self._lock:
            if self._active_engine and self._active_mode == "run":
                self._active_engine.request_rescan()
                return {"ok": True, "queued": True}
        return self.start_scan(full_rescan=False)

    def retry_failed(self) -> int:
        with self._lock:
            if self._active_engine:
                return self._active_engine.retry_failed()
        count = self.state.requeue_failed()
        if count:
            self.state.add_event("INFO", f"Re-queued {count} failed file(s).")
        return count

    def get_full_status(self) -> Dict[str, Any]:
        with self._lock:
            busy = self.is_busy
            mode = self._active_mode
            paused = self.is_paused
            auth_sessions = {k: dict(v) for k, v in self._auth_sessions.items()}
            conn_cache = dict(self._connection_status)
            cfg = self.config

        mgr = OAuthManager(cfg)
        gd_desktop_ok = self._is_gdrive_desktop_ready()
        return {
            "version": __version__,
            "source": cfg.source.provider,
            "destination": cfg.destination.provider,
            "busy": busy,
            "mode": mode,
            "paused": paused,
            "daily_limit_gb": cfg.daily_upload_limit_gb,
            "auth_connected": {
                p: (
                    mgr.is_authenticated(p)
                    or self.rclone_runtime.has_managed_remote(p)
                    or (p == "gdrive" and gd_desktop_ok)
                )
                for p in OAUTH_PROVIDERS
            },
            "gdrive_desktop_active": gd_desktop_ok,
            "gdrive_desktop_mounts": self.get_gdrive_desktop_mounts(),
            "auth_sessions": auth_sessions,
            "connections": conn_cache,
            "readiness": {
                "source": self._provider_readiness(cfg.source.provider, mgr),
                "destination": self._provider_readiness(cfg.destination.provider, mgr),
            },
            "summary": self.state.get_summary(),
            "active": self.state.get_active_files(),
            "failed": self.state.get_failed_files(limit=50),
            "skipped": self.state.get_skipped_files(limit=50),
            "events": self.state.get_recent_events(limit=60),
            "autostart": self.autostart.status(),
            "rclone": self.get_rclone_status(),
        }
