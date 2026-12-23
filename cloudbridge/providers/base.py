"""Unified StorageProvider interface and shared error/data types for any-to-any cloud transfers."""

from __future__ import annotations

import fnmatch
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

from ..state import FileRecord, StateStore


class ProviderError(RuntimeError):
    """Base error raised by any storage provider."""


class SourceNotFoundError(ProviderError):
    """File disappeared or is no longer accessible on the source provider."""


class UploadSessionExpiredError(ProviderError):
    """Destination resumable upload session expired and must be restarted cleanly."""


class QuotaExceededError(ProviderError):
    """Destination daily upload limit or storage quota exceeded."""


@dataclass
class ScanStats:
    pages_fetched: int = 0
    folders_seen: int = 0
    files_added: int = 0
    files_updated: int = 0
    files_unchanged: int = 0
    files_skipped: int = 0
    files_deleted: int = 0


@dataclass
class DownloadHandle:
    """Provider-specific handle returned by open_download() for byte-range streaming."""

    source_id: str
    total_size: int
    download_url: Optional[str] = None
    extra: Optional[Dict[str, Any]] = None


@dataclass
class UploadSession:
    """State of a destination resumable upload session (persisted in SQLite)."""

    session_token: str
    next_offset: int
    completed: bool = False
    dest_file_id: Optional[str] = None


@dataclass
class ChunkResult:
    completed: bool
    next_offset: int
    dest_file_id: Optional[str] = None
    updated_session_token: Optional[str] = None


def matches_skip_patterns(name: str, rel_path: str, patterns: List[str]) -> Optional[str]:
    for pat in patterns:
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(rel_path, pat):
            return pat
    return None


def join_rel_path(*parts: str) -> str:
    cleaned = [p.strip("/") for p in parts if p and p.strip("/")]
    return "/".join(cleaned)


class StorageProvider(ABC):
    """Abstract interface implemented by every cloud/local drive provider (both Source & Destination)."""

    provider_type: str = ""
    display_name: str = ""
    auth_mode: str = "none"  # "oauth_device" | "oauth_browser" | "credentials" | "none"
    description: str = ""

    # Destination chunk constraints (engine aligns chunk size to these automatically)
    chunk_alignment: int = 256 * 1024
    min_chunk_size: int = 256 * 1024
    max_chunk_size: int = 64 * 1024 * 1024
    supports_resumable_chunks: bool = True

    async def close(self) -> None:
        """Clean up HTTP clients or resources."""

    # --- Connection Verification ---

    @abstractmethod
    async def check_connection(self) -> Dict[str, Any]:
        """Verify credentials and return a human-readable account/quota summary dict."""

    # --- Source Operations ---

    @abstractmethod
    async def scan(
        self,
        state: StateStore,
        subpath: str = "",
        skip_patterns: Optional[List[str]] = None,
        on_page: Optional[Callable[[ScanStats], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
        full_rescan: bool = False,
    ) -> ScanStats:
        """Discover files/folders with resumable checkpointing in StateStore."""

    @abstractmethod
    async def open_download(self, record: FileRecord) -> DownloadHandle:
        """Prepare a file for byte-range streaming and return confirmed live size."""

    @abstractmethod
    async def read_range(self, handle: DownloadHandle, start: int, end: int) -> bytes:
        """Read exact inclusive byte range [start, end] into RAM (zero disk buffering)."""

    # --- Destination Operations ---

    @abstractmethod
    async def ensure_root(self, root_path: str) -> str:
        """Ensure destination root folder/prefix exists and return its destination handle/ID."""

    @abstractmethod
    async def ensure_folder(self, rel_folder_path: str, dest_root_id: str) -> str:
        """Ensure relative folder path exists under dest_root_id and return its destination handle/ID."""

    @abstractmethod
    async def find_existing(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
    ) -> Optional[str]:
        """Return destination ID if an identical file (name + size/hash) already exists, else None."""

    @abstractmethod
    async def upload_empty(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
    ) -> str:
        """Create a 0-byte file on destination and return its destination ID."""

    async def start_upload(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
        total_size: int,
    ) -> UploadSession:
        raise NotImplementedError(f"{self.provider_type} does not implement chunked start_upload")

    async def resume_upload(
        self,
        *,
        session_token: str,
        total_size: int,
        expected_offset: int,
    ) -> Optional[UploadSession]:
        """Probe an existing upload session. Return None if expired."""
        return None

    async def upload_chunk(
        self,
        *,
        session_token: str,
        chunk: bytes,
        start: int,
        total_size: int,
        is_final: bool,
    ) -> ChunkResult:
        raise NotImplementedError(f"{self.provider_type} does not implement upload_chunk")

    async def upload_stream(
        self,
        *,
        parent_id: str,
        rel_path: str,
        record: FileRecord,
        total_size: int,
        chunks: AsyncIterator[bytes],
    ) -> str:
        """Fallback single-request streaming upload (used by providers like WebDAV)."""
        raise NotImplementedError(f"{self.provider_type} does not implement upload_stream")
