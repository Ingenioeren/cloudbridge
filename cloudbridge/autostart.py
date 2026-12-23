"""Cross-platform background auto-start service management (Windows Scheduled Task support)."""

from __future__ import annotations

import os
import platform
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_TASK_NAME = "CloudBridge-MigrationService"


def _run_ps(script: str, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        kwargs["startupinfo"] = si
    return subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        **kwargs,
    )


class AutoStartManager:
    """Installs, queries, starts, stops, and removes CloudBridge as a background auto-start service."""

    def __init__(self, config_path: str | Path, task_name: str = DEFAULT_TASK_NAME) -> None:
        self.config_path = Path(config_path).resolve()
        self.project_dir = self.config_path.parent
        self.task_name = task_name
        self._cached_status: Optional[Dict[str, Any]] = None
        self._cached_at: float = 0.0

    @property
    def supported(self) -> bool:
        return platform.system().lower() == "windows"

    def status(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        # Cache indefinitely until force_refresh=True (install/start/stop/uninstall) so /api/status never spawns PowerShell repeatedly
        if not force_refresh and self._cached_status is not None:
            return dict(self._cached_status)

        if not self.supported:
            res_dict = {
                "supported": False,
                "platform": platform.system(),
                "task_name": self.task_name,
                "installed": False,
                "state": "unsupported",
                "message": "Built-in background task installer currently supports Windows (use systemd/launchd on Linux/macOS).",
            }
            self._cached_status = res_dict
            self._cached_at = time.time()
            return dict(res_dict)

        ps = (
            f"$t = Get-ScheduledTask -TaskName '{self.task_name}' -ErrorAction SilentlyContinue; "
            "if ($null -eq $t) { Write-Output 'NOT_INSTALLED' } "
            "else { Write-Output ('INSTALLED|' + $t.State) }"
        )
        try:
            res = _run_ps(ps)
            out = (res.stdout or "").strip()
            if out.startswith("INSTALLED|"):
                state = out.split("|", 1)[1].strip()
                res_dict = {
                    "supported": True,
                    "platform": "Windows",
                    "task_name": self.task_name,
                    "installed": True,
                    "state": state,
                    "message": f"Windows background task '{self.task_name}' is installed ({state}).",
                }
            else:
                res_dict = {
                    "supported": True,
                    "platform": "Windows",
                    "task_name": self.task_name,
                    "installed": False,
                    "state": "NotInstalled",
                    "message": "Not installed. Enable to auto-resume transfers quietly after Windows restarts.",
                }
        except Exception as exc:
            res_dict = {
                "supported": True,
                "platform": "Windows",
                "task_name": self.task_name,
                "installed": False,
                "state": "Unknown",
                "message": f"Could not query Scheduled Task: {exc}",
            }
        self._cached_status = res_dict
        self._cached_at = time.time()
        return dict(res_dict)

    def install(self, *, auto_start_transfer: bool = True) -> Dict[str, Any]:
        if not self.supported:
            raise RuntimeError("Windows Scheduled Task installation is only supported on Windows.")

        if getattr(sys, "frozen", False):
            # Running as standalone CloudBridge.exe
            exe = str(Path(sys.executable).resolve())
            args = f'-c "{self.config_path}" ui --no-browser'
        else:
            python_exe = sys.executable
            # Prefer pythonw.exe if present so the background service runs with no console window
            pythonw = Path(python_exe).with_name("pythonw.exe")
            exe = str(pythonw if pythonw.exists() else python_exe)
            args = f'-m cloudbridge -c "{self.config_path}" ui --no-browser'

        if auto_start_transfer:
            args += " --auto-start"

        ps = f"""
$ErrorActionPreference = 'Stop'
$Action = New-ScheduledTaskAction -Execute '{exe.replace("'", "''")}' -Argument '{args.replace("'", "''")}' -WorkingDirectory '{str(self.project_dir).replace("'", "''")}'
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Days 0) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 2) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName '{self.task_name}' -Action $Action -Trigger $Trigger -Settings $Settings -Description 'CloudBridge resumable cloud drive migration service' -Force | Out-Null
Write-Output 'OK'
"""
        res = _run_ps(ps)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "Unknown PowerShell error").strip()
            raise RuntimeError(f"Failed to install background service: {err}")
        return self.status(force_refresh=True)

    def start(self) -> Dict[str, Any]:
        if not self.supported:
            raise RuntimeError("Only supported on Windows.")
        res = _run_ps(f"$ErrorActionPreference='Stop'; Start-ScheduledTask -TaskName '{self.task_name}'")
        if res.returncode != 0:
            raise RuntimeError(f"Failed to start background task: {(res.stderr or res.stdout).strip()}")
        return self.status(force_refresh=True)

    def stop(self) -> Dict[str, Any]:
        if not self.supported:
            raise RuntimeError("Only supported on Windows.")
        res = _run_ps(f"Stop-ScheduledTask -TaskName '{self.task_name}' -ErrorAction SilentlyContinue")
        if res.returncode != 0 and res.stderr:
            raise RuntimeError(f"Failed to stop background task: {res.stderr.strip()}")
        return self.status(force_refresh=True)

    def uninstall(self) -> Dict[str, Any]:
        if not self.supported:
            raise RuntimeError("Only supported on Windows.")
        ps = (
            f"Stop-ScheduledTask -TaskName '{self.task_name}' -ErrorAction SilentlyContinue; "
            f"Unregister-ScheduledTask -TaskName '{self.task_name}' -Confirm:$false -ErrorAction SilentlyContinue"
        )
        _run_ps(ps)
        return self.status(force_refresh=True)
