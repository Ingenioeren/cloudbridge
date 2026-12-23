"""Managed rclone runtime discovery & one-click installer for E2EE/proprietary cloud drives.

Powers Proton Drive (SRP + OpenPGP E2EE), Jottacloud (OIDC Personal Login Token),
MEGA (E2EE), Apple iCloud Drive, and 70+ additional backends via rclone.
"""

from __future__ import annotations

import io
import os
import platform
import shutil
import stat
import subprocess
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional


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
                "message": "rclone bridge engine not installed yet. Click 'Install Engine' for Proton Drive, Jottacloud, MEGA & iCloud.",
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
            "message": f"Ready ({version or binary.name})",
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
            kwargs: Dict[str, Any] = {"capture_output": True, "text": True, "timeout": 10}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run([str(binary), "listremotes"], **kwargs)
            if res.returncode != 0:
                return []
            return [line.strip().rstrip(":") for line in res.stdout.splitlines() if line.strip()]
        except Exception:
            return []
