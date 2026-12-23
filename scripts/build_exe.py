"""Build a lean, standalone Windows CloudBridge.exe using PyInstaller."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cloudbridge.tray import save_ico

# Exclude heavy unrelated packages that may be installed in the developer's global Python env
EXCLUDED_MODULES = [
    "numpy",
    "scipy",
    "pandas",
    "matplotlib",
    "cv2",
    "sklearn",
    "xgboost",
    "vtk",
    "cadquery",
    "OCP",
    "casadi",
    "playwright",
    "fitz",
    "tkinter",
    "pytest",
    "IPython",
    "jupyter",
    "notebook",
    "PyQt5",
    "PyQt6",
    "PySide6",
    "wx",
    "trame",
    "talib",
    "yfinance",
    "ccxt",
]


def main() -> None:
    ico_path = save_ico(ROOT / "assets" / "cloudbridge.ico")
    print(f"Generated icon: {ico_path}")

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        "CloudBridge",
        "--icon",
        str(ico_path),
        # Ensure dynamic/implicit imports are bundled cleanly
        "--hidden-import",
        "pystray._win32",
        "--hidden-import",
        "PIL._tkinter_finder",
        "--collect-data",
        "certifi",
        "--distpath",
        str(ROOT / "dist"),
        "--workpath",
        str(ROOT / "build"),
        "--specpath",
        str(ROOT / "build"),
    ]

    for mod in EXCLUDED_MODULES:
        cmd.extend(["--exclude-module", mod])

    cmd.append(str(ROOT / "cloudbridge" / "entry.py"))

    print("Running PyInstaller...")
    subprocess.run(cmd, cwd=str(ROOT), check=True)

    exe = ROOT / "dist" / "CloudBridge.exe"
    size_mb = exe.stat().st_size / (1024 * 1024)
    print(f"\nBuilt successfully: {exe} ({size_mb:.1f} MB)")


if __name__ == "__main__":
    main()
