"""System tray icon & app icon helper for standalone Windows desktop execution."""

from __future__ import annotations

import logging
import threading
import webbrowser
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("cloudbridge")


def create_app_icon_image(size: int = 256):
    """Generate a crisp CloudBridge cloud-transfer icon image using Pillow."""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Rounded dark-blue badge background
    pad = int(size * 0.05)
    radius = int(size * 0.22)
    draw.rounded_rectangle([pad, pad, size - pad, size - pad], radius=radius, fill=(19, 28, 54, 255), outline=(79, 140, 255, 255), width=max(2, size // 32))

    # Stylized cloud silhouette (three overlapping circles + base rect)
    cloud_color = (79, 140, 255, 255)
    draw.ellipse([size * 0.18, size * 0.34, size * 0.50, size * 0.66], fill=cloud_color)
    draw.ellipse([size * 0.34, size * 0.20, size * 0.70, size * 0.58], fill=cloud_color)
    draw.ellipse([size * 0.54, size * 0.36, size * 0.82, size * 0.66], fill=cloud_color)
    draw.rectangle([size * 0.32, size * 0.46, size * 0.69, size * 0.66], fill=cloud_color)

    # Bright green bidirectional transfer chevron / arrow below cloud
    arrow_color = (34, 197, 94, 255)
    y = size * 0.77
    h = size * 0.045
    draw.rounded_rectangle([size * 0.24, y - h, size * 0.72, y + h], radius=max(2, int(h)), fill=arrow_color)
    draw.polygon(
        [
            (size * 0.66, y - h * 2.5),
            (size * 0.82, y),
            (size * 0.66, y + h * 2.5),
        ],
        fill=arrow_color,
    )
    return img


def save_ico(target_path: str | Path) -> Path:
    p = Path(target_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    img = create_app_icon_image(256)
    img.save(str(p), format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    return p


class TrayController:
    """Optional Windows/desktop system tray icon for windowed CloudBridge.exe."""

    def __init__(self, url: str, on_quit: Callable[[], None]) -> None:
        self.url = url
        self.on_quit = on_quit
        self._icon = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> bool:
        try:
            import pystray
        except ImportError:
            return False

        try:
            img = create_app_icon_image(64)
            menu = pystray.Menu(
                pystray.MenuItem("Open CloudBridge Dashboard", lambda _icon, _item: webbrowser.open(self.url), default=True),
                pystray.MenuItem("Quit CloudBridge", self._handle_quit),
            )
            self._icon = pystray.Icon("CloudBridge", img, "CloudBridge Migration Service", menu)
            self._thread = threading.Thread(target=self._icon.run, name="cloudbridge-tray", daemon=True)
            self._thread.start()
            return True
        except Exception as exc:
            logger.debug("Tray icon unavailable: %s", exc)
            return False

    def _handle_quit(self, icon: object, _item: object) -> None:
        try:
            icon.stop()  # type: ignore[attr-defined]
        except Exception:
            pass
        self.on_quit()

    def stop(self) -> None:
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                pass
            self._icon = None
