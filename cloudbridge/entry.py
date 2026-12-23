"""PyInstaller entrypoint for standalone CloudBridge.exe."""

from __future__ import annotations

import multiprocessing
import sys


def main() -> None:
    multiprocessing.freeze_support()
    from cloudbridge.cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
