"""Universal provider-agnostic resumable streaming transfer orchestrator (Any Drive -> Any Drive)."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import AsyncIterator, Optional

from .config import Config
from .providers.base import (
    ProviderError,
    QuotaExceededError,
    ScanStats,
    SourceNotFoundError,
    StorageProvider,
    UploadSessionExpiredError,
)
from .state import FileRecord, StateStore
from .throttle import BandwidthLimiter

logger = logging.getLogger("cloudbridge")


class _TransferInterrupted(Exception):
    """Raised when engine pauses or stops cleanly mid-file (preserving exact byte offset)."""


class _QuotaPauseRequested(Exception):
    """Raised when rolling 24h upload safety brake triggers."""


def format_bytes(num_bytes: float) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    val = float(num_bytes)
    for unit in units:
        if abs(val) < 1024.0 or unit == units[-1]:
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.2f} TB"


class TransferEngine:
    """Orchestrates resumable scanning, zero-disk chunk streaming, and quota protection between ANY two StorageProviders."""

    def __init__(
        self,
        config: Config,
        state: StateStore,
        source: StorageProvider,
        dest: StorageProvider,
    ) -> None:
        self.config = config
        self.state = state
        self.source = source
        self.dest = dest
        self.throttle = BandwidthLimiter(config.max_bandwidth_mbps)

        self._stop_flag = threading.Event()
        self._pause_flag = threading.Event()
        self._rescan_flag = threading.Event()
        self._quota_resume_at: float = 0.0
        self._dest_root_id: Optional[str] = None

        # Persist active route metadata for dashboard & CLI status
        self.state.set_meta("source_provider", source.display_name)
        self.state.set_meta("dest_provider", dest.display_name)

    @property
    def effective_chunk_size(self) -> int:
        return self.config.aligned_chunk_size(
            alignment_bytes=self.dest.chunk_alignment,
            min_bytes=self.dest.min_chunk_size,
            max_bytes=self.dest.max_chunk_size,
        )

    # --- Thread-safe external controls ---

    def stop(self) -> None:
        self._stop_flag.set()
        self.state.set_meta("engine_state", "stopping")
        self.state.set_meta("status_message", "Gracefully checkpointing active chunks...")

    def pause(self) -> None:
        self._pause_flag.set()
        self.state.set_meta("engine_state", "paused")
        self.state.set_meta("status_message", "Paused by user (all chunk offsets saved)")
        self.state.add_event("INFO", "Transfer paused by user.")

    def resume(self) -> None:
        self._pause_flag.clear()
        self._quota_resume_at = 0.0
        self.state.set_meta("engine_state", "running")
        self.state.set_meta("status_message", f"Streaming {self.source.display_name} -> {self.dest.display_name}")
        self.state.add_event("INFO", "Transfer resumed.")

    def request_rescan(self) -> None:
        self._rescan_flag.set()
        self.state.add_event("INFO", f"Incremental rescan requested on {self.source.display_name}.")

    def retry_failed(self) -> int:
        count = self.state.requeue_failed()
        if count > 0:
            self.state.add_event("INFO", f"Re-queued {count} failed file(s) for retry.")
        return count

    @property
    def is_paused(self) -> bool:
        return self._pause_flag.is_set()

    @property
    def is_stopping(self) -> bool:
        return self._stop_flag.is_set()

    # --- Scan & Run ---

    async def scan_only(self, full_rescan: bool = False) -> ScanStats:
        self.state.set_meta("engine_state", "scanning")
        self.state.set_meta("status_message", f"Scanning {self.source.display_name}...")
        self.state.add_event("INFO", f"Starting scan on {self.source.display_name}...")

        def on_page(stats: ScanStats) -> None:
            self.state.set_meta(
                "status_message",
                f"Scanning {self.source.display_name}: page {stats.pages_fetched}, "
                f"+{stats.files_added} new, {stats.files_updated} updated, {stats.folders_seen} folders",
            )

        stats = await self.source.scan(
            state=self.state,
            subpath=self.config.source.path,
            skip_patterns=self.config.skip_patterns,
            on_page=on_page,
            should_stop=self._stop_flag.is_set,
            full_rescan=full_rescan,
        )
        self.state.add_event(
            "INFO",
            f"Scan complete ({self.source.display_name}): {stats.pages_fetched} pages, "
            f"+{stats.files_added} added, {stats.files_updated} updated, "
            f"{stats.files_unchanged} unchanged, {stats.files_skipped} skipped.",
        )
        if not self._stop_flag.is_set():
            self.state.set_meta("engine_state", "idle")
            self.state.set_meta("status_message", "Scan complete")
        return stats

    async def run(self, *, skip_initial_scan: bool = False, watch_mode: bool = False) -> None:
        self._stop_flag.clear()
        self.state.prune_old_transfer_log()

        recovered = self.state.recover_interrupted_files()
        if recovered:
            msg = f"Recovered {recovered} interrupted file(s) — resuming from saved chunk offsets."
            logger.info(msg)
            self.state.add_event("INFO", msg)

        self.state.set_meta("engine_state", "initializing")
        self.state.set_meta("status_message", f"Preparing destination on {self.dest.display_name}...")
        self._dest_root_id = await self.dest.ensure_root(self.config.destination.path)

        needs_scan = (
            not skip_initial_scan
            or self.state.get_meta("last_scan_completed_at") is None
        )
        if needs_scan and not self._stop_flag.is_set():
            await self.scan_only(full_rescan=False)

        if self._stop_flag.is_set():
            self.state.set_meta("engine_state", "stopped")
            return

        chunk_mb = self.effective_chunk_size / (1024 * 1024)
        self.state.set_meta("engine_state", "running")
        self.state.set_meta(
            "status_message",
            f"Streaming {self.source.display_name} -> {self.dest.display_name}",
        )
        self.state.add_event(
            "INFO",
            f"Started {self.source.display_name} -> {self.dest.display_name} "
            f"(concurrency={self.config.concurrency}, chunk={chunk_mb:.2f} MiB, "
            f"max_mbps={self.config.max_bandwidth_mbps or 'unlimited'}).",
        )

        workers = [
            asyncio.create_task(self._worker_loop(worker_id=i + 1, watch_mode=watch_mode))
            for i in range(max(1, self.config.concurrency))
        ]
        controller = asyncio.create_task(self._controller_loop(watch_mode=watch_mode))

        try:
            await asyncio.gather(*workers, controller)
        finally:
            for t in workers + [controller]:
                if not t.done():
                    t.cancel()
            if self._stop_flag.is_set():
                self.state.set_meta("engine_state", "stopped")
                self.state.set_meta("status_message", "Stopped cleanly — progress saved.")
                self.state.add_event("INFO", "Transfer engine stopped cleanly.")
            else:
                summary = self.state.get_summary()
                failed = summary["counts"]["failed"]
                if failed > 0:
                    self.state.set_meta("engine_state", "completed_with_errors")
                    self.state.set_meta("status_message", f"Finished with {failed} failed file(s).")
                else:
                    self.state.set_meta("engine_state", "completed")
                    self.state.set_meta(
                        "status_message",
                        f"All files migrated from {self.source.display_name} to {self.dest.display_name}!",
                    )
                self.state.add_event("INFO", self.state.get_meta("status_message", "Done."))

    async def _controller_loop(self, *, watch_mode: bool) -> None:
        while not self._stop_flag.is_set():
            if self._rescan_flag.is_set():
                self._rescan_flag.clear()
                try:
                    await self.scan_only(full_rescan=False)
                    if not self._pause_flag.is_set() and not self._stop_flag.is_set():
                        self.state.set_meta("engine_state", "running")
                        self.state.set_meta(
                            "status_message",
                            f"Streaming {self.source.display_name} -> {self.dest.display_name}",
                        )
                except Exception as exc:
                    self.state.add_event("ERROR", f"Rescan failed: {exc}")

            if not watch_mode and not self._pause_flag.is_set():
                if not self.state.has_pending_or_active() and not self._rescan_flag.is_set():
                    return

            await asyncio.sleep(0.5)

    def _check_quota_available(self) -> bool:
        now = time.time()
        if now < self._quota_resume_at:
            return False
        limit = self.config.daily_upload_limit_bytes
        if limit <= 0:
            return True
        used = self.state.rolling_bytes(86400)
        if used >= limit:
            self._quota_resume_at = now + 300.0
            msg = (
                f"24h upload safety limit reached ({format_bytes(used)} / {format_bytes(limit)}). "
                "Auto-pausing until rolling 24h quota frees up..."
            )
            self.state.set_meta("engine_state", "waiting_quota")
            self.state.set_meta("status_message", msg)
            self.state.add_event("WARN", msg)
            return False
        return True

    async def _worker_loop(self, *, worker_id: int, watch_mode: bool) -> None:
        while not self._stop_flag.is_set():
            if self._pause_flag.is_set():
                await asyncio.sleep(0.3)
                continue
            if not self._check_quota_available():
                await asyncio.sleep(1.0)
                continue

            record = self.state.claim_next_file()
            if record is None:
                wait_s = self.state.next_retry_wait_seconds()
                if wait_s is not None:
                    await asyncio.sleep(min(wait_s, 1.0))
                    continue
                if watch_mode:
                    await asyncio.sleep(1.0)
                    continue
                if self.state.has_pending_or_active():
                    await asyncio.sleep(0.3)
                    continue
                return

            await self._process_file(worker_id, record)

    async def _process_file(self, worker_id: int, record: FileRecord) -> None:
        assert self._dest_root_id is not None
        try:
            await self._transfer_single_file(record)
        except _TransferInterrupted:
            self.state.release_for_retry(
                record.source_id,
                error="Paused / interrupted cleanly",
                max_retries=self.config.max_retries,
                delay_seconds=0.0,
                clear_session=False,
                increment_retry=False,
            )
        except _QuotaPauseRequested:
            self.state.release_for_retry(
                record.source_id,
                error="Waiting for 24h upload quota window",
                max_retries=self.config.max_retries,
                delay_seconds=60.0,
                clear_session=False,
                increment_retry=False,
            )
        except QuotaExceededError as exc:
            self._quota_resume_at = time.time() + 1800.0
            msg = f"{self.dest.display_name} quota exceeded: {exc}. Auto-pausing for 30 minutes."
            logger.warning(msg)
            self.state.set_meta("engine_state", "waiting_quota")
            self.state.set_meta("status_message", msg)
            self.state.add_event("WARN", msg)
            self.state.release_for_retry(
                record.source_id,
                error=str(exc),
                max_retries=self.config.max_retries,
                delay_seconds=1800.0,
                clear_session=False,
                increment_retry=False,
            )
        except SourceNotFoundError as exc:
            logger.warning("[W%d] Source file missing, skipping: %s", worker_id, record.path)
            self.state.mark_skipped(record.source_id, str(exc))
            self.state.add_event("WARN", f"Skipped missing file: {record.path}")
        except UploadSessionExpiredError as exc:
            logger.info("[W%d] Upload session expired for %s, restarting cleanly", worker_id, record.path)
            self.state.release_for_retry(
                record.source_id,
                error=str(exc),
                max_retries=self.config.max_retries,
                delay_seconds=2.0,
                clear_session=True,
                increment_retry=True,
            )
        except (ProviderError, Exception) as exc:
            backoff = min(3600.0, 15.0 * (2 ** record.retry_count))
            status = self.state.release_for_retry(
                record.source_id,
                error=str(exc),
                max_retries=self.config.max_retries,
                delay_seconds=backoff,
                clear_session=False,
                increment_retry=True,
            )
            logger.error(
                "[W%d] Error transferring %s (status=%s, retry=%d/%d): %s",
                worker_id,
                record.path,
                status,
                record.retry_count + 1,
                self.config.max_retries,
                exc,
            )
            self.state.add_event(
                "ERROR" if status == "failed" else "WARN",
                f"{record.path}: {exc} ({'marked failed' if status == 'failed' else f'retrying in {int(backoff)}s'})",
            )

    async def _transfer_single_file(self, record: FileRecord) -> None:
        assert self._dest_root_id is not None

        if self._stop_flag.is_set() or self._pause_flag.is_set():
            raise _TransferInterrupted()

        parent_dest_id = await self.dest.ensure_folder(record.parent_path, self._dest_root_id)

        # Deduplication check if no active upload session
        if self.config.verify_existing_on_dest and not record.upload_session:
            existing_id = await self.dest.find_existing(parent_id=parent_dest_id, rel_path=record.path, record=record)
            if existing_id:
                self.state.mark_completed(record.source_id, existing_id, record.size)
                self.state.add_event("INFO", f"Already on {self.dest.display_name} (verified): {record.path}")
                return

        if record.size == 0:
            dest_id = await self.dest.upload_empty(parent_id=parent_dest_id, rel_path=record.path, record=record)
            self.state.mark_completed(record.source_id, dest_id, 0)
            self.state.add_event("INFO", f"Transferred (0 B): {record.path}")
            return

        dl_handle = await self.source.open_download(record)
        total_size = dl_handle.total_size if dl_handle.total_size >= 0 else record.size

        if total_size == 0:
            dest_id = await self.dest.upload_empty(parent_id=parent_dest_id, rel_path=record.path, record=record)
            self.state.mark_completed(record.source_id, dest_id, 0)
            return

        chunk_size = self.effective_chunk_size

        # Streaming-only destination fallback (e.g., standard WebDAV PUT) — still 0 bytes local disk!
        if not self.dest.supports_resumable_chunks:
            await self._transfer_via_stream(record, parent_dest_id, dl_handle, total_size, chunk_size)
            return

        session_token = record.upload_session
        offset = 0

        if session_token and total_size != record.size:
            session_token = None

        if session_token:
            resumed = await self.dest.resume_upload(
                session_token=session_token,
                total_size=total_size,
                expected_offset=record.bytes_uploaded,
            )
            if resumed is None:
                session_token = None
            elif resumed.completed and resumed.dest_file_id:
                self.state.mark_completed(record.source_id, resumed.dest_file_id, total_size)
                self.state.add_event("INFO", f"Confirmed completed on resume: {record.path}")
                return
            else:
                session_token = resumed.session_token
                offset = resumed.next_offset
                self.state.save_upload_session(record.source_id, session_token, offset)
                if offset > 0:
                    self.state.add_event(
                        "INFO",
                        f"Resuming {record.path} at {format_bytes(offset)} / {format_bytes(total_size)}",
                    )

        if not session_token:
            sess = await self.dest.start_upload(
                parent_id=parent_dest_id,
                rel_path=record.path,
                record=record,
                total_size=total_size,
            )
            session_token = sess.session_token
            offset = sess.next_offset
            self.state.save_upload_session(record.source_id, session_token, offset)

        # Core zero-disk streaming loop: read [offset, end] from Source -> PUT to Destination
        while offset < total_size:
            if self._stop_flag.is_set() or self._pause_flag.is_set():
                raise _TransferInterrupted()
            if not self._check_quota_available():
                raise _QuotaPauseRequested()

            end = min(offset + chunk_size - 1, total_size - 1)
            is_final = end == total_size - 1

            chunk = await self.source.read_range(dl_handle, offset, end)
            await self.throttle.acquire(len(chunk))

            result = await self.dest.upload_chunk(
                session_token=session_token,
                chunk=chunk,
                start=offset,
                total_size=total_size,
                is_final=is_final,
            )

            if result.updated_session_token is not None:
                session_token = result.updated_session_token

            advanced = max(0, result.next_offset - offset)
            offset = result.next_offset
            self.state.update_progress(
                record.source_id,
                offset,
                delta_bytes=advanced,
                upload_session=session_token,
            )

            if result.completed:
                if not result.dest_file_id:
                    raise ProviderError(f"Upload completed for {record.path} without destination file ID")
                self.state.mark_completed(record.source_id, result.dest_file_id, total_size)
                self.state.add_event("INFO", f"Transferred ({format_bytes(total_size)}): {record.path}")
                return

        raise ProviderError(f"Reached end of {record.path} without completion signal from {self.dest.display_name}")

    async def _transfer_via_stream(
        self,
        record: FileRecord,
        parent_dest_id: str,
        dl_handle: object,
        total_size: int,
        chunk_size: int,
    ) -> None:
        async def _chunk_gen() -> AsyncIterator[bytes]:
            offset = 0
            while offset < total_size:
                if self._stop_flag.is_set() or self._pause_flag.is_set():
                    raise _TransferInterrupted()
                end = min(offset + chunk_size - 1, total_size - 1)
                data = await self.source.read_range(dl_handle, offset, end)  # type: ignore[arg-type]
                await self.throttle.acquire(len(data))
                offset = end + 1
                self.state.update_progress(record.source_id, offset, delta_bytes=len(data))
                yield data

        dest_id = await self.dest.upload_stream(
            parent_id=parent_dest_id,
            rel_path=record.path,
            record=record,
            total_size=total_size,
            chunks=_chunk_gen(),
        )
        self.state.mark_completed(record.source_id, dest_id, total_size)
        self.state.add_event("INFO", f"Transferred ({format_bytes(total_size)}): {record.path}")
