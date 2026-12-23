"""Provider registry and factory for all supported cloud & local drive hosters."""

from __future__ import annotations

from typing import Dict, List, Optional, Type

import httpx

from ..auth import OAuthManager
from ..config import Config
from ..state import StateStore
from .base import StorageProvider
from .box import BoxProvider
from .dropbox import DropboxProvider
from .gdrive import GDriveProvider
from .gdrive_desktop import GDriveDesktopProvider, detect_gdrive_desktop_mounts
from .local import LocalProvider
from .onedrive import OneDriveProvider
from .pcloud import PCloudProvider
from .rclone_bridge import (
    ICloudDriveProvider,
    JottacloudProvider,
    ManagedOAuthBridgeProvider,
    MegaProvider,
    ProtonDriveProvider,
    RcloneBridgeProvider,
)
from ..rclone_runtime import EASY_OAUTH_BACKENDS, RcloneRuntime
from .s3 import S3Provider
from .webdav import WebDAVProvider

PROVIDER_CLASSES: Dict[str, Type[StorageProvider]] = {
    "onedrive": OneDriveProvider,
    "gdrive": GDriveProvider,
    "dropbox": DropboxProvider,
    "protondrive": ProtonDriveProvider,
    "jottacloud": JottacloudProvider,
    "pcloud": PCloudProvider,
    "mega": MegaProvider,
    "icloud": ICloudDriveProvider,
    "box": BoxProvider,
    "s3": S3Provider,
    "webdav": WebDAVProvider,
    "local": LocalProvider,
    "rclone": RcloneBridgeProvider,
}

OAUTH_PROVIDERS = ("onedrive", "gdrive", "dropbox", "box", "pcloud")
RCLONE_POWERED_PROVIDERS = ("protondrive", "jottacloud", "mega", "icloud", "rclone")


def list_providers() -> List[Type[StorageProvider]]:
    return list(PROVIDER_CLASSES.values())


def create_provider(
    provider_type: str,
    *,
    config: Config,
    auth: OAuthManager,
    state: StateStore,
    http_client: Optional[httpx.AsyncClient] = None,
) -> StorageProvider:
    key = provider_type.lower().strip()
    if key not in PROVIDER_CLASSES:
        supported = ", ".join(PROVIDER_CLASSES.keys())
        raise ValueError(f"Unknown provider '{provider_type}'. Supported providers: {supported}")

    # If user signed in via 1-Click Easy OAuth (no custom Azure/Google developer app), route via managed rclone bridge!
    if key in EASY_OAUTH_BACKENDS and not auth.is_authenticated(key):
        rt = RcloneRuntime(config.data_dir)
        if rt.has_managed_remote(key):
            return ManagedOAuthBridgeProvider(
                provider_key=key,
                display_name=PROVIDER_CLASSES[key].display_name,
                state=state,
                data_dir=config.data_dir,
                http_client=http_client,
            )

    if key == "onedrive":
        return OneDriveProvider(auth=auth, state=state, http_client=http_client)
    if key == "gdrive":
        gd_cfg = config.provider_config("gdrive")
        if str(gd_cfg.get("desktop_mount_path", "")).strip():
            return GDriveDesktopProvider(provider_cfg=gd_cfg, state=state)
        return GDriveProvider(auth=auth, state=state, http_client=http_client)
    if key == "dropbox":
        return DropboxProvider(auth=auth, state=state, http_client=http_client)
    if key == "box":
        return BoxProvider(auth=auth, state=state, http_client=http_client)
    if key == "pcloud":
        return PCloudProvider(
            provider_cfg=config.provider_config("pcloud"),
            auth=auth,
            state=state,
            http_client=http_client,
        )
    if key == "protondrive":
        return ProtonDriveProvider(
            provider_cfg=config.provider_config("protondrive"),
            state=state,
            data_dir=config.data_dir,
            http_client=http_client,
        )
    if key == "jottacloud":
        return JottacloudProvider(
            provider_cfg=config.provider_config("jottacloud"),
            state=state,
            data_dir=config.data_dir,
            http_client=http_client,
        )
    if key == "mega":
        return MegaProvider(
            provider_cfg=config.provider_config("mega"),
            state=state,
            data_dir=config.data_dir,
            http_client=http_client,
        )
    if key == "icloud":
        return ICloudDriveProvider(
            provider_cfg=config.provider_config("icloud"),
            state=state,
            data_dir=config.data_dir,
            http_client=http_client,
        )
    if key == "rclone":
        return RcloneBridgeProvider(
            provider_cfg=config.provider_config("rclone"),
            state=state,
            data_dir=config.data_dir,
            http_client=http_client,
        )
    if key == "s3":
        return S3Provider(provider_cfg=config.provider_config("s3"), state=state, http_client=http_client)
    if key == "webdav":
        return WebDAVProvider(provider_cfg=config.provider_config("webdav"), state=state, http_client=http_client)
    if key == "local":
        return LocalProvider(provider_cfg=config.provider_config("local"), state=state)

    raise ValueError(f"Unsupported provider: {provider_type}")
