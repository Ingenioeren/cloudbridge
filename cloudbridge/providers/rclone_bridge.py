"""Zero-disk rclone streaming bridge powering Proton Drive, Jottacloud, MEGA, iCloud & 70+ cloud hosters."""

from __future__ import annotations

import asyncio
import atexit
import os
import secrets
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

import httpx

from ..rclone_runtime import RcloneRuntime
from ..state import FileRecord, StateStore
from .base import (
    DownloadHandle,
    ProviderError,
    ScanStats,
    StorageProvider,
)
from .webdav import WebDAVProvider


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class RcloneBridgeProvider(StorageProvider):
    """Bridges any rclone-supported backend (Proton Drive, Jottacloud, MEGA, iCloud, etc.) into CloudBridge.

    Runs an ephemeral, localhost-only, randomly-authenticated `rclone serve webdav --vfs-cache-mode off`
    sidecar on demand. All encryption (e.g. Proton Drive SRP + OpenPGP E2EE, MEGA E2EE) and OIDC token
    handling (Jottacloud) happen natively inside rclone in RAM — ZERO temp disk buffering!
    """

    provider_type = "rclone"
    display_name = "CloudBridge Extended (70+ Hosters)"
    auth_mode = "credentials"
    description = "Connect any of 70+ extra cloud drives (Koofr, Yandex, Filen, Storj, Seafile, GCS, Azure, SFTP...)"
    rclone_backend: str = ""  # Subclasses override (e.g. 'protondrive', 'jottacloud', 'mega', 'iclouddrive')

    chunk_alignment = 1024 * 1024
    min_chunk_size = 1024 * 1024
    max_chunk_size = 16 * 1024 * 1024
    supports_resumable_chunks = False  # Streams zero-disk through loopback WebDAV PUT

    def __init__(
        self,
        provider_cfg: Dict[str, Any],
        state: StateStore,
        data_dir: str | Path,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.cfg = dict(provider_cfg)
        self.state = state
        self.data_dir = Path(data_dir).resolve()
        self.runtime = RcloneRuntime(self.data_dir)
        self._injected_client = http_client

        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._dav: Optional[WebDAVProvider] = None
        self._start_lock = asyncio.Lock()
        self._registered_atexit = False

    def _build_remote_spec(self) -> tuple[str, Optional[Path], Optional[Dict[str, str]]]:
        """Return (remote_target, config_file_or_None, create_params_or_None).

        If create_params is returned, we run `rclone config create <name> <backend> ...` into
        CloudBridge's isolated `data/rclone.conf` so passwords are obscured and OIDC tokens (Jottacloud)
        are persisted cleanly across restarts!
        """
        remote_name = str(self.cfg.get("remote_name", "")).strip().rstrip(":")
        if self.provider_type == "rclone" and remote_name:
            # Use user's existing rclone remote directly
            custom_conf = str(self.cfg.get("config_path", "")).strip()
            return f"{remote_name}:", (Path(custom_conf) if custom_conf else None), None

        backend = self.rclone_backend or str(self.cfg.get("backend_type", "")).strip()
        if not backend:
            raise ProviderError(
                "rclone provider requires either an existing 'remote_name' or a 'backend_type' + options."
            )

        params = self._extract_rclone_params()
        managed_name = f"cb_{self.provider_type}"
        return f"{managed_name}:", self.runtime.config_file, {"name": managed_name, "type": backend, **params}

    def _extract_rclone_params(self) -> Dict[str, str]:
        """Parse generic extra options (key=value lines) for the universal `rclone` provider."""
        raw_opts = str(self.cfg.get("options", "") or "")
        out: Dict[str, str] = {}
        for line in raw_opts.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
        return out

    def _ensure_rclone_remote_configured(self, binary: Path, conf_path: Path, spec: Dict[str, str]) -> None:
        """Create or update the managed remote in data/rclone.conf using `rclone config create`."""
        name = spec["name"]
        backend = spec["type"]
        kv = {k: v for k, v in spec.items() if k not in ("name", "type") and v != ""}

        # Check if managed remote already exists and we have no new credentials to overwrite
        # (e.g., Jottacloud already exchanged its one-time Personal Login Token into a refresh token!)
        if self._should_preserve_existing_remote(conf_path, name, kv):
            return

        conf_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [str(binary), "--config", str(conf_path), "config", "create", name, backend]
        for k, v in kv.items():
            cmd.append(f"{k}={v}")
        cmd.append("--non-interactive")

        kwargs: Dict[str, Any] = {"capture_output": True, "text": True, "timeout": 45}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(cmd, **kwargs)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "Unknown rclone config error").strip()
            raise ProviderError(f"Failed configuring {self.display_name} in rclone: {err[:400]}")

    def _should_preserve_existing_remote(self, conf_path: Path, remote_name: str, new_kv: Dict[str, str]) -> bool:
        return False

    async def _ensure_sidecar(self) -> WebDAVProvider:
        if self._dav is not None and self._proc is not None and self._proc.poll() is None:
            return self._dav

        async with self._start_lock:
            if self._dav is not None and self._proc is not None and self._proc.poll() is None:
                return self._dav

            binary = self.runtime.find_binary()
            if not binary:
                raise ProviderError(
                    f"{self.display_name} requires the rclone bridge engine. "
                    "Click 'Install Engine' in Setup & Accounts (or run: python -m cloudbridge install-rclone)."
                )

            target, conf_path, create_spec = self._build_remote_spec()
            if create_spec and conf_path is not None:
                await asyncio.to_thread(self._ensure_rclone_remote_configured, binary, conf_path, create_spec)

            port = _find_free_port()
            user = "cb"
            pwd = secrets.token_urlsafe(24)

            cmd = [
                str(binary),
                "serve",
                "webdav",
                target,
                "--addr",
                f"127.0.0.1:{port}",
                "--user",
                user,
                "--pass",
                pwd,
                "--vfs-cache-mode",
                "off",
                "--log-level",
                "ERROR",
            ]
            if conf_path is not None:
                cmd.extend(["--config", str(conf_path)])

            popen_kwargs: Dict[str, Any] = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.PIPE,
            }
            if os.name == "nt":
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

            self._proc = subprocess.Popen(cmd, **popen_kwargs)
            if not self._registered_atexit:
                atexit.register(self._kill_sidecar_sync)
                self._registered_atexit = True

            # Wait up to 20s for localhost WebDAV sidecar to start accepting connections
            deadline = time.time() + 20.0
            ready = False
            while time.time() < deadline:
                if self._proc.poll() is not None:
                    stderr_txt = ""
                    if self._proc.stderr:
                        try:
                            stderr_txt = self._proc.stderr.read().decode("utf-8", errors="replace").strip()
                        except Exception:
                            pass
                    raise ProviderError(
                        f"{self.display_name} bridge failed to start: {stderr_txt or f'exit code {self._proc.returncode}'}"
                    )
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                        ready = True
                        break
                except OSError:
                    await asyncio.sleep(0.2)

            if not ready:
                self._kill_sidecar_sync()
                raise ProviderError(f"Timed out waiting for {self.display_name} bridge sidecar to start.")

            dav_cfg = {
                "base_url": f"http://127.0.0.1:{port}",
                "username": user,
                "password": pwd,
            }
            self._dav = WebDAVProvider(dav_cfg, self.state, http_client=self._injected_client)
            self._dav.display_name = self.display_name
            return self._dav

    def _kill_sidecar_sync(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    async def close(self) -> None:
        if self._dav is not None:
            await self._dav.close()
            self._dav = None
        self._kill_sidecar_sync()

    # --- Delegated StorageProvider methods ---

    async def check_connection(self) -> Dict[str, Any]:
        dav = await self._ensure_sidecar()
        info = await dav.check_connection()
        target, _, _ = self._build_remote_spec()
        info["provider"] = self.display_name
        info["account"] = self._account_label(target)
        return info

    def _account_label(self, target: str) -> str:
        return target

    async def scan(
        self,
        state: StateStore,
        subpath: str = "",
        skip_patterns: Optional[List[str]] = None,
        on_page: Optional[Callable[[ScanStats], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
        full_rescan: bool = False,
    ) -> ScanStats:
        dav = await self._ensure_sidecar()
        return await dav.scan(
            state=state,
            subpath=subpath,
            skip_patterns=skip_patterns,
            on_page=on_page,
            should_stop=should_stop,
            full_rescan=full_rescan,
        )

    async def open_download(self, record: FileRecord) -> DownloadHandle:
        dav = await self._ensure_sidecar()
        return await dav.open_download(record)

    async def read_range(self, handle: DownloadHandle, start: int, end: int) -> bytes:
        dav = await self._ensure_sidecar()
        return await dav.read_range(handle, start, end)

    async def ensure_root(self, root_path: str) -> str:
        dav = await self._ensure_sidecar()
        return await dav.ensure_root(root_path)

    async def ensure_folder(self, rel_folder_path: str, dest_root_id: str) -> str:
        dav = await self._ensure_sidecar()
        return await dav.ensure_folder(rel_folder_path, dest_root_id)

    async def find_existing(self, *, parent_id: str, rel_path: str, record: FileRecord) -> Optional[str]:
        dav = await self._ensure_sidecar()
        return await dav.find_existing(parent_id=parent_id, rel_path=rel_path, record=record)

    async def upload_empty(self, *, parent_id: str, rel_path: str, record: FileRecord) -> str:
        dav = await self._ensure_sidecar()
        return await dav.upload_empty(parent_id=parent_id, rel_path=rel_path, record=record)

    async def upload_stream(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
        total_size: int,
        chunks: AsyncIterator[bytes],
    ) -> str:
        dav = await self._ensure_sidecar()
        return await dav.upload_stream(
            parent_id=parent_id,
            rel_path=rel_path,
            record=record,
            total_size=total_size,
            chunks=chunks,
        )


class ProtonDriveProvider(RcloneBridgeProvider):
    """Proton Drive — Zero-Knowledge End-to-End Encrypted cloud drive (via native rclone E2EE bridge)."""

    provider_type = "protondrive"
    display_name = "Proton Drive (E2EE)"
    auth_mode = "credentials"
    description = "Proton Drive with full zero-knowledge OpenPGP/SRP encryption (zero-disk streaming bridge)"
    rclone_backend = "protondrive"

    def _extract_rclone_params(self) -> Dict[str, str]:
        username = str(self.cfg.get("username", "")).strip()
        password = str(self.cfg.get("password", ""))
        otp = str(self.cfg.get("otp_2fa", "")).strip()
        mailbox_pw = str(self.cfg.get("mailbox_password", ""))
        if not username or not password:
            raise ProviderError("Proton Drive requires 'username' (Proton email) and 'password'.")
        params = {"username": username, "password": password}
        if otp:
            params["2fa"] = otp
        if mailbox_pw:
            params["mailbox_password"] = mailbox_pw
        return params

    def _account_label(self, target: str) -> str:
        return str(self.cfg.get("username", target))


class JottacloudProvider(RcloneBridgeProvider):
    """Jottacloud (Jotta Drive) — Norwegian privacy-focused cloud drive via Personal Login Token."""

    provider_type = "jottacloud"
    display_name = "Jottacloud (Jotta Drive)"
    auth_mode = "credentials"
    description = "Jottacloud / Jotta Drive — Personal Login Token OIDC auth & zero-disk streaming"
    rclone_backend = "jottacloud"

    def _extract_rclone_params(self) -> Dict[str, str]:
        token = str(self.cfg.get("login_token", "")).strip()
        device = str(self.cfg.get("device", "")).strip()
        mountpoint = str(self.cfg.get("mountpoint", "")).strip()
        # Note: if already exchanged into rclone.conf, token may be blank on subsequent runs
        params: Dict[str, str] = {"config_type": "standard"}
        if token:
            params["config_login_token"] = token
        if device:
            params["device"] = device
        if mountpoint:
            params["mountpoint"] = mountpoint
        return params

    def _should_preserve_existing_remote(self, conf_path: Path, remote_name: str, new_kv: Dict[str, str]) -> bool:
        """Jottacloud Personal Login Tokens are single-use! Once exchanged and saved in rclone.conf, keep the refresh token."""
        if not conf_path.exists():
            return False
        text = conf_path.read_text(encoding="utf-8", errors="ignore")
        has_section = f"[{remote_name}]" in text and "token =" in text
        if not has_section:
            return False
        # Only reconfigure if user explicitly pasted a NEW login token different from last exchanged one
        last_tok = self.state.get_meta("jottacloud_last_login_token_hash")
        cur_tok = new_kv.get("config_login_token", "")
        if not cur_tok:
            return True
        import hashlib

        cur_hash = hashlib.sha256(cur_tok.encode("utf-8")).hexdigest()
        return cur_hash == last_tok

    def _ensure_rclone_remote_configured(self, binary: Path, conf_path: Path, spec: Dict[str, str]) -> None:
        if not spec.get("config_login_token") and not self._should_preserve_existing_remote(conf_path, spec["name"], spec):
            raise ProviderError(
                "Jottacloud requires a Personal Login Token from https://www.jottacloud.com/web/secure."
            )
        super()._ensure_rclone_remote_configured(binary, conf_path, spec)
        if spec.get("config_login_token"):
            import hashlib

            h = hashlib.sha256(spec["config_login_token"].encode("utf-8")).hexdigest()
            self.state.set_meta("jottacloud_last_login_token_hash", h)

    def _account_label(self, target: str) -> str:
        dev = self.cfg.get("device") or "Jotta"
        mp = self.cfg.get("mountpoint") or "Archive"
        return f"Jottacloud ({dev}/{mp})"


class MegaProvider(RcloneBridgeProvider):
    """MEGA — Zero-Knowledge End-to-End Encrypted cloud storage."""

    provider_type = "mega"
    display_name = "MEGA (E2EE)"
    auth_mode = "credentials"
    description = "MEGA encrypted cloud drive (zero-disk CloudBridge Sync Engine)"
    rclone_backend = "mega"

    def _extract_rclone_params(self) -> Dict[str, str]:
        user = str(self.cfg.get("username", "")).strip()
        pw = str(self.cfg.get("password", ""))
        if not user or not pw:
            raise ProviderError("MEGA requires 'username' (email) and 'password'.")
        return {"user": user, "pass": pw}

    def _account_label(self, target: str) -> str:
        return str(self.cfg.get("username", target))


class ICloudDriveProvider(RcloneBridgeProvider):
    """Apple iCloud Drive."""

    provider_type = "icloud"
    display_name = "Apple iCloud Drive"
    auth_mode = "credentials"
    description = "Apple iCloud Drive (Apple ID, password & trust token — zero-disk CloudBridge Sync Engine)"
    rclone_backend = "iclouddrive"

    def _extract_rclone_params(self) -> Dict[str, str]:
        apple_id = str(self.cfg.get("apple_id", "")).strip()
        pw = str(self.cfg.get("password", ""))
        trust = str(self.cfg.get("trust_token", "")).strip()
        if not apple_id or not pw:
            raise ProviderError("iCloud Drive requires 'apple_id' and 'password'.")
        params = {"apple_id": apple_id, "password": pw}
        if trust:
            params["trust_token"] = trust
        return params

    def _account_label(self, target: str) -> str:
        return str(self.cfg.get("apple_id", target))


class ManagedOAuthBridgeProvider(RcloneBridgeProvider):
    """Uses an already-authorized 1-click OAuth remote ([cb_<provider>]) stored in data/rclone.conf."""

    def __init__(
        self,
        *,
        provider_key: str,
        display_name: str,
        state: StateStore,
        data_dir: str | Path,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        super().__init__({}, state=state, data_dir=data_dir, http_client=http_client)
        self.provider_type = provider_key
        self.display_name = display_name

    def _build_remote_spec(self) -> tuple[str, Optional[Path], Optional[Dict[str, str]]]:
        return f"cb_{self.provider_type}:", self.runtime.config_file, None

    def _account_label(self, target: str) -> str:
        return f"{self.display_name} (1-Click OAuth)"
