"""Configuration management for CloudBridge (any-to-any cloud drive migration)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List

import yaml

SUPPORTED_PROVIDERS = (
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
)


def _default_providers_dict() -> Dict[str, Dict[str, Any]]:
    return {
        "onedrive": {"client_id": "", "tenant": "common"},
        "gdrive": {
            "desktop_mount_path": "",
            "desktop_min_free_gb": 15.0,
            "desktop_max_cache_gb": 12.0,
            "credentials_file": "credentials.json",
            "client_id": "",
            "client_secret": "",
        },
        "dropbox": {"app_key": "", "app_secret": ""},
        "protondrive": {"username": "", "password": "", "otp_2fa": "", "mailbox_password": ""},
        "jottacloud": {"login_token": "", "device": "", "mountpoint": ""},
        "pcloud": {"client_id": "", "client_secret": "", "region": "us"},
        "mega": {"username": "", "password": ""},
        "icloud": {"apple_id": "", "password": "", "trust_token": ""},
        "box": {"client_id": "", "client_secret": ""},
        "s3": {
            "endpoint_url": "",
            "region": "us-east-1",
            "bucket": "",
            "access_key_id": "",
            "secret_access_key": "",
        },
        "webdav": {"base_url": "", "username": "", "password": ""},
        "local": {"base_path": ""},
        "rclone": {"remote_name": "", "backend_type": "", "options": "", "config_path": ""},
    }


@dataclass
class EndpointConfig:
    provider: str = "onedrive"
    path: str = ""  # subpath for source, root_folder for destination


@dataclass
class Config:
    source: EndpointConfig = field(default_factory=lambda: EndpointConfig(provider="onedrive", path=""))
    destination: EndpointConfig = field(
        default_factory=lambda: EndpointConfig(provider="gdrive", path="CloudBridge Migration")
    )

    # Provider-specific settings (only populate the providers you use)
    providers: Dict[str, Dict[str, Any]] = field(default_factory=_default_providers_dict)

    # Streaming & performance (zero local disk buffering)
    chunk_size_mb: int = 8  # Auto-aligned to destination provider chunk alignment
    concurrency: int = 3  # Parallel file streams
    max_bandwidth_mbps: float = 0.0  # 0 = unlimited

    # Smart resume & safety
    verify_existing_on_dest: bool = True
    daily_upload_limit_gb: float = 700.0  # Safety brake (0 = disabled; 700 GB recommended for Google Drive)
    max_retries: int = 6
    skip_patterns: List[str] = field(
        default_factory=lambda: [
            "desktop.ini",
            "Thumbs.db",
            ".DS_Store",
            "~$*",
            "*.tmp",
        ]
    )

    # Local storage
    data_dir: str = "data"
    state_db_path: str = ""
    token_store_path: str = ""

    # Web Dashboard
    dashboard_enabled: bool = True
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8765

    def __post_init__(self) -> None:
        if isinstance(self.source, dict):
            self.source = EndpointConfig(
                provider=str(self.source.get("provider", "onedrive")).lower(),
                path=str(self.source.get("path", self.source.get("subpath", ""))),
            )
        if isinstance(self.destination, dict):
            self.destination = EndpointConfig(
                provider=str(self.destination.get("provider", "gdrive")).lower(),
                path=str(self.destination.get("path", self.destination.get("root_folder", ""))),
            )

        self.source.provider = self.source.provider.lower()
        self.destination.provider = self.destination.provider.lower()

        # Ensure all default provider dicts exist
        defaults = _default_providers_dict()
        for name, dvals in defaults.items():
            merged = dict(dvals)
            merged.update(self.providers.get(name, {}) or {})
            self.providers[name] = merged

        # Load Google credentials.json automatically if present
        gd = self.providers["gdrive"]
        if gd.get("credentials_file") and (not gd.get("client_id") or not gd.get("client_secret")):
            self._load_google_credentials_json(str(gd["credentials_file"]))

        # Environment variable overrides
        self._apply_env_overrides()

        base = Path(self.data_dir)
        if not self.state_db_path:
            self.state_db_path = str(base / "transfer_state.db")
        if not self.token_store_path:
            self.token_store_path = str(base / "tokens.json")

    def _apply_env_overrides(self) -> None:
        env_map = [
            ("CLOUDBRIDGE_ONEDRIVE_CLIENT_ID", "onedrive", "client_id"),
            ("CLOUDBRIDGE_ONEDRIVE_TENANT", "onedrive", "tenant"),
            ("CLOUDBRIDGE_GDRIVE_CLIENT_ID", "gdrive", "client_id"),
            ("CLOUDBRIDGE_GDRIVE_CLIENT_SECRET", "gdrive", "client_secret"),
            ("CLOUDBRIDGE_DROPBOX_APP_KEY", "dropbox", "app_key"),
            ("CLOUDBRIDGE_DROPBOX_APP_SECRET", "dropbox", "app_secret"),
            ("CLOUDBRIDGE_BOX_CLIENT_ID", "box", "client_id"),
            ("CLOUDBRIDGE_BOX_CLIENT_SECRET", "box", "client_secret"),
            ("CLOUDBRIDGE_S3_ACCESS_KEY_ID", "s3", "access_key_id"),
            ("CLOUDBRIDGE_S3_SECRET_ACCESS_KEY", "s3", "secret_access_key"),
            ("CLOUDBRIDGE_S3_BUCKET", "s3", "bucket"),
            ("CLOUDBRIDGE_S3_ENDPOINT_URL", "s3", "endpoint_url"),
            ("CLOUDBRIDGE_S3_REGION", "s3", "region"),
            ("CLOUDBRIDGE_WEBDAV_BASE_URL", "webdav", "base_url"),
            ("CLOUDBRIDGE_WEBDAV_USERNAME", "webdav", "username"),
            ("CLOUDBRIDGE_WEBDAV_PASSWORD", "webdav", "password"),
        ]
        for env_key, prov, field_name in env_map:
            val = os.environ.get(env_key)
            if val:
                self.providers[prov][field_name] = val

    def _load_google_credentials_json(self, path_str: str) -> None:
        p = Path(path_str)
        if not p.exists():
            return
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return
        section = raw.get("installed") or raw.get("web") or raw
        if not self.providers["gdrive"].get("client_id"):
            self.providers["gdrive"]["client_id"] = section.get("client_id", "")
        if not self.providers["gdrive"].get("client_secret"):
            self.providers["gdrive"]["client_secret"] = section.get("client_secret", "")

    def provider_config(self, provider: str) -> Dict[str, Any]:
        return self.providers.get(provider.lower(), {})

    def aligned_chunk_size(self, alignment_bytes: int, min_bytes: int = 256 * 1024, max_bytes: int = 128 * 1024 * 1024) -> int:
        raw = max(1, int(self.chunk_size_mb)) * 1024 * 1024
        raw = max(min_bytes, min(raw, max_bytes))
        if alignment_bytes <= 1:
            return raw
        aligned = (raw // alignment_bytes) * alignment_bytes
        if aligned < min_bytes:
            # Round up to next multiple >= min_bytes
            aligned = ((min_bytes + alignment_bytes - 1) // alignment_bytes) * alignment_bytes
        return aligned

    @property
    def daily_upload_limit_bytes(self) -> int:
        if self.daily_upload_limit_gb <= 0:
            return 0
        return int(self.daily_upload_limit_gb * 1024 * 1024 * 1024)

    def ensure_dirs(self) -> None:
        Path(self.data_dir).mkdir(parents=True, exist_ok=True)
        Path(self.state_db_path).parent.mkdir(parents=True, exist_ok=True)
        Path(self.token_store_path).parent.mkdir(parents=True, exist_ok=True)

    @classmethod
    def load(cls, path: str | Path) -> "Config":
        p = Path(path)
        if not p.exists():
            return cls()
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}

        # Backward compatibility with legacy v1 flat config keys
        if "source" not in data and ("onedrive_client_id" in data or "source_subpath" in data):
            data["source"] = {"provider": "onedrive", "path": data.pop("source_subpath", "")}
            data["destination"] = {"provider": "gdrive", "path": data.pop("destination_root_folder", "OneDrive Migration")}
            provs = data.setdefault("providers", {})
            provs.setdefault("onedrive", {}).update(
                {
                    "client_id": data.pop("onedrive_client_id", ""),
                    "tenant": data.pop("onedrive_tenant", "common"),
                }
            )
            provs.setdefault("gdrive", {}).update(
                {
                    "credentials_file": data.pop("gdrive_credentials_file", "credentials.json"),
                    "client_id": data.pop("gdrive_client_id", ""),
                    "client_secret": data.pop("gdrive_client_secret", ""),
                }
            )
            if "verify_existing_on_gdrive" in data:
                data["verify_existing_on_dest"] = data.pop("verify_existing_on_gdrive")

        known_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in known_fields}
        return cls(**filtered)

    def save(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(self)
        p.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")


def render_config_template(source_provider: str = "onedrive", dest_provider: str = "gdrive") -> str:
    return f"""# CloudBridge Configuration — Universal Any-to-Any Cloud Drive Migration
# Supported providers: onedrive | gdrive | dropbox | box | s3 | webdav | local

source:
  provider: "{source_provider}"
  path: ""                          # "" = entire drive, or e.g. "Photos/2024"

destination:
  provider: "{dest_provider}"
  path: "CloudBridge Migration"     # Destination root folder/prefix ("" = drive root)

# Fill in credentials ONLY for your chosen source and destination providers (see README.md).
providers:
  onedrive:
    client_id: ""                   # Microsoft Entra Application (client) ID
    tenant: "common"                # "common" supports Personal + Work/School

  gdrive:
    credentials_file: "credentials.json"  # Google Cloud OAuth Desktop JSON
    client_id: ""
    client_secret: ""

  dropbox:
    app_key: ""                     # Dropbox App Console -> App key (PKCE, secret optional)
    app_secret: ""

  box:
    client_id: ""                   # Box Developer Console -> OAuth 2.0 Client ID
    client_secret: ""

  s3:                               # Works with AWS S3, Backblaze B2, Cloudflare R2, Wasabi, MinIO
    endpoint_url: ""                # Leave blank for AWS S3, or set e.g. https://s3.us-west-004.backblazeb2.com
    region: "us-east-1"
    bucket: ""
    access_key_id: ""
    secret_access_key: ""

  webdav:                           # Works with Nextcloud, ownCloud, Koofr, pCloud, Synology NAS, Hetzner
    base_url: ""                    # e.g. https://cloud.example.com/remote.php/dav/files/alice
    username: ""
    password: ""

  local:                            # Local folder, external USB drive, or mapped network/SMB share
    base_path: ""                   # e.g. D:\\CloudBackup

# --- Streaming & Performance (Zero Disk Buffering) ---
chunk_size_mb: 8                    # Auto-aligned to destination provider (RAM ≈ concurrency * chunk_size_mb)
concurrency: 3                      # Parallel file streams
max_bandwidth_mbps: 0.0             # 0 = unlimited; e.g. 50.0 to throttle bandwidth

# --- Smart Resume & Quota Safety ---
verify_existing_on_dest: true       # Skip files already present with matching size on destination
daily_upload_limit_gb: 700.0        # 700 GB safety brake (Google Drive cap is 750 GB/24h; set 0 to disable)
max_retries: 6
skip_patterns:
  - "desktop.ini"
  - "Thumbs.db"
  - ".DS_Store"
  - "~$*"
  - "*.tmp"

# --- Local State & Live Dashboard ---
data_dir: "data"
dashboard_enabled: true
dashboard_host: "127.0.0.1"
dashboard_port: 8765
"""
