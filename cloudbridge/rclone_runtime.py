"""Managed rclone runtime discovery & one-click installer for E2EE/proprietary cloud drives.

Powers Proton Drive (SRP + OpenPGP E2EE), Jottacloud (OIDC Personal Login Token),
MEGA (E2EE), Apple iCloud Drive, and 70+ additional backends via rclone.
"""

from __future__ import annotations

import configparser
import io
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import threading
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, Optional

EASY_OAUTH_BACKENDS: Dict[str, str] = {
    "onedrive": "onedrive",
    "gdrive": "drive",
    "dropbox": "dropbox",
    "box": "box",
    "pcloud": "pcloud",
}

_AUTH_URL_RE = re.compile(r"https?://127\.0\.0\.1:\d+/auth\S*")
_TOKEN_BLOCK_RE = re.compile(r"--->\s*(\{.*?\})\s*<---", re.S)


def _hidden_subprocess_kwargs() -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kwargs["startupinfo"] = si
    return kwargs


def _download_url_for_platform() -> tuple[str, str]:
    sys_name = platform.system().lower()
    machine = platform.machine().lower()
    is_arm = "arm" in machine or "aarch64" in machine

    if sys_name == "windows":
        arch = "arm64" if is_arm else "amd64"
        return f"https://downloads.rclone.org/rclone-current-windows-{arch}.zip", "rclone.exe"
    if sys_name == "darwin":
        arch = "arm64" if is_arm else "amd64"
        return f"https://downloads.rclone.org/rclone-current-osx-{arch}.zip", "rclone"
    arch = "arm64" if is_arm else "amd64"
    return f"https://downloads.rclone.org/rclone-current-linux-{arch}.zip", "rclone"


class RcloneRuntime:
    """Locates or downloads the official rclone binary into CloudBridge's local data/bin directory."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.bin_dir = self.data_dir / "bin"
        self.config_file = self.data_dir / "rclone.conf"
        self._exe_name = "rclone.exe" if platform.system().lower() == "windows" else "rclone"
        self._active_auth_proc: Optional[subprocess.Popen[str]] = None

    def cancel_active_oauth(self) -> None:
        proc = self._active_auth_proc
        self._active_auth_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def find_binary(self) -> Optional[Path]:
        managed = self.bin_dir / self._exe_name
        if managed.exists() and managed.is_file():
            return managed
        on_path = shutil.which("rclone")
        if on_path:
            return Path(on_path)
        return None

    def status(self) -> Dict[str, Any]:
        binary = self.find_binary()
        if not binary:
            return {
                "installed": False,
                "path": None,
                "version": None,
                "managed": False,
                "message": "CloudBridge Sync Engine not installed yet. Click 'Install CloudBridge Sync Engine' for 1-Click Sign-In, Proton Drive, Jottacloud, MEGA & iCloud.",
            }
        version = None
        try:
            kwargs: Dict[str, Any] = {"capture_output": True, "text": True, "timeout": 8}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run([str(binary), "version"], **kwargs)
            first = (res.stdout or "").splitlines()[0] if res.stdout else ""
            version = first.strip() or None
        except Exception:
            pass
        return {
            "installed": True,
            "path": str(binary),
            "version": version,
            "managed": binary.parent == self.bin_dir,
            "message": "CloudBridge Sync Engine is installed and ready.",
        }

    def install(self) -> Dict[str, Any]:
        """Download and extract the official rclone binary into data/bin/."""
        url, exe_name = _download_url_for_platform()
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        target = self.bin_dir / exe_name

        req = urllib.request.Request(url, headers={"User-Agent": "CloudBridge/2.1"})
        with urllib.request.urlopen(req, timeout=120) as resp:
            zip_bytes = resp.read()

        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            member = next((n for n in zf.namelist() if n.endswith("/" + exe_name) or n == exe_name), None)
            if not member:
                raise RuntimeError(f"Downloaded rclone archive did not contain {exe_name}")
            tmp = target.with_suffix(".tmp")
            with zf.open(member) as src, tmp.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            os.replace(tmp, target)

        if os.name != "nt":
            target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        return self.status()

    def list_user_remotes(self) -> list[str]:
        """List existing remotes from the user's default rclone config (for custom rclone mode)."""
        binary = self.find_binary()
        if not binary:
            return []
        try:
            kwargs: Dict[str, Any] = {"capture_output": True, "text": True, "timeout": 10, **_hidden_subprocess_kwargs()}
            res = subprocess.run([str(binary), "listremotes"], **kwargs)
            if res.returncode != 0:
                return []
            return [line.strip().rstrip(":") for line in res.stdout.splitlines() if line.strip()]
        except Exception:
            return []

    def has_managed_remote(self, provider_key: str) -> bool:
        """Check whether CloudBridge's managed data/rclone.conf has a configured [cb_<provider>] section."""
        if not self.config_file.exists():
            return False
        cp = configparser.RawConfigParser()
        try:
            cp.read(self.config_file, encoding="utf-8")
        except Exception:
            return False
        sec = f"cb_{provider_key.lower()}"
        return cp.has_section(sec) and (cp.has_option(sec, "token") or cp.has_option(sec, "type"))

    def write_managed_remote(self, provider_key: str, backend_type: str, values: Dict[str, str]) -> None:
        """Write/update [cb_<provider>] safely inside data/rclone.conf without disturbing other remotes."""
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        cp = configparser.RawConfigParser()
        if self.config_file.exists():
            try:
                cp.read(self.config_file, encoding="utf-8")
            except Exception:
                pass
        sec = f"cb_{provider_key.lower()}"
        if cp.has_section(sec):
            cp.remove_section(sec)
        cp.add_section(sec)
        cp.set(sec, "type", backend_type)
        for k, v in values.items():
            if v is not None and str(v) != "":
                cp.set(sec, k, str(v))
        tmp = self.config_file.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            cp.write(fh)
        os.replace(tmp, self.config_file)

    def remove_managed_remote(self, provider_key: str) -> None:
        if not self.config_file.exists():
            return
        cp = configparser.RawConfigParser()
        try:
            cp.read(self.config_file, encoding="utf-8")
        except Exception:
            return
        sec = f"cb_{provider_key.lower()}"
        if cp.has_section(sec):
            cp.remove_section(sec)
            tmp = self.config_file.with_suffix(".tmp")
            with tmp.open("w", encoding="utf-8") as fh:
                cp.write(fh)
            os.replace(tmp, self.config_file)

    def authorize_easy_oauth(
        self,
        provider_key: str,
        *,
        on_auth_url: Optional[Callable[[str], None]] = None,
        extra_opts: Optional[Dict[str, str]] = None,
        timeout_seconds: int = 300,
    ) -> Dict[str, Any]:
        """Run 1-click browser OAuth via rclone's verified built-in app credentials (NO Azure/Google Cloud setup!).

        Works seamlessly for Personal OneDrive, Personal Google Drive, Dropbox, Box, and pCloud.
        """
        prov = provider_key.lower().strip()
        backend = EASY_OAUTH_BACKENDS.get(prov)
        if not backend:
            raise RuntimeError(f"Easy 1-click OAuth is not available for '{prov}'.")

        binary = self.find_binary()
        if not binary:
            self.install()
            binary = self.find_binary()
        if not binary:
            raise RuntimeError("Could not locate or install rclone engine for 1-click login.")

        self.cancel_active_oauth()
        cmd = [str(binary), "authorize", backend]
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_hidden_subprocess_kwargs(),
        )
        self._active_auth_proc = proc

        collected: list[str] = []
        url_emitted = False

        def _reader() -> None:
            nonlocal url_emitted
            assert proc.stdout is not None
            for line in proc.stdout:
                collected.append(line)
                if not url_emitted:
                    m = _AUTH_URL_RE.search(line)
                    if m:
                        url_emitted = True
                        if on_auth_url:
                            on_auth_url(m.group(0))

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        try:
            rc = proc.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise RuntimeError(f"{prov} sign-in timed out after {timeout_seconds} seconds.")
        t.join(timeout=3.0)

        output = "".join(collected)
        if rc != 0:
            raise RuntimeError(f"{prov} sign-in failed (exit {rc}): {output[-400:].strip()}")

        m_tok = _TOKEN_BLOCK_RE.search(output)
        if not m_tok:
            raise RuntimeError(f"Could not read OAuth token from rclone output: {output[-400:].strip()}")

        token_json_str = m_tok.group(1).strip()
        token_obj = json.loads(token_json_str)
        values: Dict[str, str] = {"token": token_json_str}

        if prov == "onedrive":
            # Auto-detect Personal vs Business OneDrive drive_id & drive_type via Microsoft Graph!
            access_tok = token_obj.get("access_token", "")
            req = urllib.request.Request(
                "https://graph.microsoft.com/v1.0/me/drive?$select=id,driveType,owner",
                headers={"Authorization": f"Bearer {access_tok}", "User-Agent": "CloudBridge/2.4"},
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                drive_info = json.loads(resp.read().decode("utf-8"))
            drive_id = str(drive_info.get("id", "")).strip()
            drive_type = str(drive_info.get("driveType", "personal")).strip()
            if not drive_id:
                raise RuntimeError("Signed in to Microsoft, but no OneDrive drive was found on this account.")
            values["drive_id"] = drive_id
            values["drive_type"] = drive_type
        elif prov == "gdrive":
            values["scope"] = "drive"
        elif prov == "pcloud":
            region = str((extra_opts or {}).get("region", "us")).lower().strip()
            values["hostname"] = "eapi.pcloud.com" if region == "eu" else "api.pcloud.com"

        self.write_managed_remote(prov, backend, values)
        return {"ok": True, "provider": prov, "backend": backend, "extra": {k: v for k, v in values.items() if k != "token"}}
