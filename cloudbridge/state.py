"""Provider-agnostic SQLite WAL persistent state store for resumable scanning and mid-file transfers."""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=15000;

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS folders (
    source_id TEXT PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    parent_source_id TEXT,
    name TEXT NOT NULL,
    dest_id TEXT,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_folders_path ON folders(path);

CREATE TABLE IF NOT EXISTS files (
    source_id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    parent_path TEXT NOT NULL,
    name TEXT NOT NULL,
    size INTEGER NOT NULL,
    mime_type TEXT,
    created_time TEXT,
    modified_time TEXT,
    sha1_hash TEXT,
    sha256_hash TEXT,
    quickxor_hash TEXT,
    etag TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    dest_id TEXT,
    upload_session TEXT,
    bytes_uploaded INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL DEFAULT 0,
    last_error TEXT,
    started_at REAL,
    completed_at REAL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_files_status_retry ON files(status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_files_path ON files(path);

CREATE TABLE IF NOT EXISTS transfer_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    bytes INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_transfer_log_ts ON transfer_log(ts);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
"""


@dataclass
class FileRecord:
    source_id: str
    path: str
    parent_path: str
    name: str
    size: int
    mime_type: Optional[str]
    created_time: Optional[str]
    modified_time: Optional[str]
    sha1_hash: Optional[str]
    sha256_hash: Optional[str]
    quickxor_hash: Optional[str]
    etag: Optional[str]
    status: str
    dest_id: Optional[str]
    upload_session: Optional[str]
    bytes_uploaded: int
    retry_count: int
    next_retry_at: float
    last_error: Optional[str]
    started_at: Optional[float]
    completed_at: Optional[float]
    updated_at: float

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "FileRecord":
        return cls(**dict(row))


class StateStore:
    """Thread-safe SQLite store backing all transfer state, scan cursors, upload sessions, and telemetry."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- Meta key/value ---

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def delete_meta(self, key: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM meta WHERE key = ?", (key,))

    # --- Folders ---

    def upsert_folder(
        self,
        source_id: str,
        path: str,
        name: str,
        parent_source_id: Optional[str] = None,
        dest_id: Optional[str] = None,
    ) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO folders(source_id, path, parent_source_id, name, dest_id, updated_at)
                VALUES(?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    path = excluded.path,
                    parent_source_id = excluded.parent_source_id,
                    name = excluded.name,
                    dest_id = COALESCE(excluded.dest_id, folders.dest_id),
                    updated_at = excluded.updated_at
                """,
                (source_id, path, parent_source_id, name, dest_id, now),
            )

    def get_folder_dest_id(self, path: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT dest_id FROM folders WHERE path = ?", (path,)).fetchone()
            return row["dest_id"] if row and row["dest_id"] else None

    def set_folder_dest_id(self, path: str, dest_id: str) -> None:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE folders SET dest_id = ?, updated_at = ? WHERE path = ?",
                (dest_id, now, path),
            )
            if cur.rowcount == 0:
                synthetic_id = f"path:{path}"
                name = path.rsplit("/", 1)[-1] if path else ""
                self._conn.execute(
                    """
                    INSERT INTO folders(source_id, path, parent_source_id, name, dest_id, updated_at)
                    VALUES(?, ?, NULL, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET dest_id = excluded.dest_id, updated_at = excluded.updated_at
                    """,
                    (synthetic_id, path, name, dest_id, now),
                )

    # --- Files ---

    def upsert_discovered_file(
        self,
        *,
        source_id: str,
        path: str,
        parent_path: str,
        name: str,
        size: int,
        mime_type: Optional[str] = None,
        created_time: Optional[str] = None,
        modified_time: Optional[str] = None,
        sha1_hash: Optional[str] = None,
        sha256_hash: Optional[str] = None,
        quickxor_hash: Optional[str] = None,
        etag: Optional[str] = None,
        status: str = "pending",
        last_error: Optional[str] = None,
    ) -> str:
        """Insert or update a file discovered from any source provider.

        Preserves 'completed' status if file content (size/etag/hash/modified_time) is unchanged.
        Returns one of: 'inserted', 'unchanged', 'updated', 'skipped'.
        """
        now = time.time()
        with self._lock:
            existing = self._conn.execute(
                "SELECT status, size, etag, modified_time, quickxor_hash, sha256_hash, path "
                "FROM files WHERE source_id = ?",
                (source_id,),
            ).fetchone()

            if existing is None:
                self._conn.execute(
                    """
                    INSERT INTO files(
                        source_id, path, parent_path, name, size, mime_type,
                        created_time, modified_time, sha1_hash, sha256_hash, quickxor_hash,
                        etag, status, last_error, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        source_id,
                        path,
                        parent_path,
                        name,
                        size,
                        mime_type,
                        created_time,
                        modified_time,
                        sha1_hash,
                        sha256_hash,
                        quickxor_hash,
                        etag,
                        status,
                        last_error,
                        now,
                    ),
                )
                return "skipped" if status == "skipped" else "inserted"

            changed = (
                existing["size"] != size
                or (etag and existing["etag"] and existing["etag"] != etag)
                or (quickxor_hash and existing["quickxor_hash"] and existing["quickxor_hash"] != quickxor_hash)
                or (sha256_hash and existing["sha256_hash"] and existing["sha256_hash"] != sha256_hash)
                or (modified_time and existing["modified_time"] and existing["modified_time"] != modified_time)
            )

            if existing["status"] == "completed" and not changed:
                if existing["path"] != path:
                    self._conn.execute(
                        "UPDATE files SET path = ?, parent_path = ?, name = ?, updated_at = ? WHERE source_id = ?",
                        (path, parent_path, name, now, source_id),
                    )
                return "unchanged"

            if existing["status"] == "skipped" and status == "skipped":
                return "unchanged"

            if changed:
                self._conn.execute(
                    """
                    UPDATE files SET
                        path = ?, parent_path = ?, name = ?, size = ?, mime_type = ?,
                        created_time = ?, modified_time = ?, sha1_hash = ?, sha256_hash = ?,
                        quickxor_hash = ?, etag = ?, status = ?, upload_session = NULL,
                        bytes_uploaded = 0, retry_count = 0, next_retry_at = 0,
                        last_error = ?, updated_at = ?
                    WHERE source_id = ?
                    """,
                    (
                        path,
                        parent_path,
                        name,
                        size,
                        mime_type,
                        created_time,
                        modified_time,
                        sha1_hash,
                        sha256_hash,
                        quickxor_hash,
                        etag,
                        status,
                        last_error,
                        now,
                        source_id,
                    ),
                )
                return "updated"

            self._conn.execute(
                """
                UPDATE files SET
                    path = ?, parent_path = ?, name = ?, mime_type = ?,
                    created_time = ?, modified_time = ?, updated_at = ?
                WHERE source_id = ?
                """,
                (path, parent_path, name, mime_type, created_time, modified_time, now, source_id),
            )
            return "unchanged"

    def mark_deleted_on_source(self, source_id: str) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE files SET status = 'deleted_on_source', updated_at = ? "
                "WHERE source_id = ? AND status != 'completed'",
                (now, source_id),
            )

    def mark_deleted_by_path(self, path: str) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE files SET status = 'deleted_on_source', updated_at = ? "
                "WHERE path = ? AND status != 'completed'",
                (now, path),
            )

    def recover_interrupted_files(self) -> int:
        """Return any 'in_progress' files to 'pending' WITHOUT clearing upload_session or bytes_uploaded."""
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE files SET status = 'pending', next_retry_at = 0, updated_at = ? WHERE status = 'in_progress'",
                (now,),
            )
            return cur.rowcount

    def claim_next_file(self) -> Optional[FileRecord]:
        """Atomically claim the next ready pending file, prioritizing active resumable sessions."""
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    """
                    SELECT * FROM files
                    WHERE status = 'pending' AND next_retry_at <= ?
                    ORDER BY
                        CASE WHEN upload_session IS NOT NULL AND bytes_uploaded > 0 THEN 0 ELSE 1 END,
                        retry_count ASC,
                        size ASC
                    LIMIT 1
                    """,
                    (now,),
                ).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return None
                self._conn.execute(
                    "UPDATE files SET status = 'in_progress', started_at = COALESCE(started_at, ?), updated_at = ? "
                    "WHERE source_id = ?",
                    (now, now, row["source_id"]),
                )
                updated = self._conn.execute(
                    "SELECT * FROM files WHERE source_id = ?", (row["source_id"],)
                ).fetchone()
                self._conn.execute("COMMIT")
                return FileRecord.from_row(updated)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def save_upload_session(self, source_id: str, upload_session: str, bytes_uploaded: int = 0) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE files SET upload_session = ?, bytes_uploaded = ?, updated_at = ? WHERE source_id = ?",
                (upload_session, bytes_uploaded, now, source_id),
            )

    def update_progress(
        self,
        source_id: str,
        bytes_uploaded: int,
        delta_bytes: int = 0,
        upload_session: Optional[str] = None,
    ) -> None:
        now = time.time()
        with self._lock:
            if upload_session is not None:
                self._conn.execute(
                    "UPDATE files SET bytes_uploaded = ?, upload_session = ?, updated_at = ? WHERE source_id = ?",
                    (bytes_uploaded, upload_session, now, source_id),
                )
            else:
                self._conn.execute(
                    "UPDATE files SET bytes_uploaded = ?, updated_at = ? WHERE source_id = ?",
                    (bytes_uploaded, now, source_id),
                )
            if delta_bytes > 0:
                self._conn.execute(
                    "INSERT INTO transfer_log(ts, bytes) VALUES(?, ?)",
                    (now, delta_bytes),
                )

    def mark_completed(self, source_id: str, dest_id: str, size: int) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                UPDATE files SET
                    status = 'completed',
                    dest_id = ?,
                    upload_session = NULL,
                    bytes_uploaded = ?,
                    last_error = NULL,
                    completed_at = ?,
                    updated_at = ?
                WHERE source_id = ?
                """,
                (dest_id, size, now, now, source_id),
            )

    def mark_skipped(self, source_id: str, reason: str) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                UPDATE files SET
                    status = 'skipped',
                    upload_session = NULL,
                    last_error = ?,
                    updated_at = ?
                WHERE source_id = ?
                """,
                (reason, now, source_id),
            )

    def release_for_retry(
        self,
        source_id: str,
        error: str,
        max_retries: int,
        delay_seconds: float,
        clear_session: bool = False,
        increment_retry: bool = True,
    ) -> str:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT retry_count FROM files WHERE source_id = ?", (source_id,)
            ).fetchone()
            current_retries = row["retry_count"] if row else 0
            new_retries = current_retries + 1 if increment_retry else current_retries
            new_status = "failed" if (increment_retry and new_retries >= max_retries) else "pending"
            next_retry = now + delay_seconds if new_status == "pending" else 0

            if clear_session:
                self._conn.execute(
                    """
                    UPDATE files SET
                        status = ?, retry_count = ?, next_retry_at = ?, last_error = ?,
                        upload_session = NULL, bytes_uploaded = 0, updated_at = ?
                    WHERE source_id = ?
                    """,
                    (new_status, new_retries, next_retry, error[:1000], now, source_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE files SET
                        status = ?, retry_count = ?, next_retry_at = ?, last_error = ?, updated_at = ?
                    WHERE source_id = ?
                    """,
                    (new_status, new_retries, next_retry, error[:1000], now, source_id),
                )
            return new_status

    def requeue_failed(self) -> int:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE files SET status = 'pending', retry_count = 0, next_retry_at = 0, updated_at = ? "
                "WHERE status = 'failed'",
                (now,),
            )
            return cur.rowcount

    def get_file(self, source_id: str) -> Optional[FileRecord]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM files WHERE source_id = ?", (source_id,)).fetchone()
            return FileRecord.from_row(row) if row else None

    def next_retry_wait_seconds(self) -> Optional[float]:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(next_retry_at) AS next_ts FROM files WHERE status = 'pending'"
            ).fetchone()
            if not row or row["next_ts"] is None:
                return None
            return max(0.0, float(row["next_ts"]) - now)

    def has_pending_or_active(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM files WHERE status IN ('pending', 'in_progress') LIMIT 1"
            ).fetchone()
            return row is not None

    # --- Telemetry, Quotas & Events ---

    def rolling_bytes(self, window_seconds: int = 86400) -> int:
        cutoff = time.time() - window_seconds
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(bytes), 0) AS total FROM transfer_log WHERE ts >= ?",
                (cutoff,),
            ).fetchone()
            return int(row["total"]) if row else 0

    def prune_old_transfer_log(self, keep_seconds: int = 172800) -> None:
        cutoff = time.time() - keep_seconds
        with self._lock:
            self._conn.execute("DELETE FROM transfer_log WHERE ts < ?", (cutoff,))

    def add_event(self, level: str, message: str) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO events(ts, level, message) VALUES(?, ?, ?)",
                (now, level.upper(), message[:1000]),
            )
            self._conn.execute(
                "DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 500)"
            )

    def get_recent_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ts, level, message FROM events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_active_files(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT source_id, path, name, size, bytes_uploaded, started_at, updated_at
                FROM files WHERE status = 'in_progress'
                ORDER BY started_at ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def get_failed_files(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT source_id, path, name, size, bytes_uploaded, retry_count, last_error, updated_at
                FROM files WHERE status = 'failed'
                ORDER BY updated_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_skipped_files(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT source_id, path, name, size, last_error, updated_at
                FROM files WHERE status = 'skipped'
                ORDER BY updated_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_summary(self) -> Dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    status,
                    COUNT(*) AS count,
                    COALESCE(SUM(size), 0) AS total_bytes,
                    COALESCE(SUM(bytes_uploaded), 0) AS uploaded_bytes
                FROM files
                GROUP BY status
                """
            ).fetchall()

            by_status: Dict[str, Dict[str, int]] = {}
            for r in rows:
                by_status[r["status"]] = {
                    "count": int(r["count"]),
                    "total_bytes": int(r["total_bytes"]),
                    "uploaded_bytes": int(r["uploaded_bytes"]),
                }

            active_statuses = ("pending", "in_progress", "completed", "failed")
            total_files = sum(by_status.get(s, {}).get("count", 0) for s in active_statuses)
            total_bytes = sum(by_status.get(s, {}).get("total_bytes", 0) for s in active_statuses)
            completed_bytes = by_status.get("completed", {}).get("total_bytes", 0)
            in_progress_bytes = by_status.get("in_progress", {}).get("uploaded_bytes", 0)
            pending_partial_bytes = by_status.get("pending", {}).get("uploaded_bytes", 0)
            transferred_bytes = completed_bytes + in_progress_bytes + pending_partial_bytes

            bytes_24h = self.rolling_bytes(86400)
            bytes_60s = self.rolling_bytes(60)
            speed_bps = bytes_60s / 60.0
            remaining_bytes = max(0, total_bytes - transferred_bytes)
            eta_seconds = (remaining_bytes / speed_bps) if speed_bps > 1.0 else None

            return {
                "total_files": total_files,
                "total_bytes": total_bytes,
                "transferred_bytes": transferred_bytes,
                "remaining_bytes": remaining_bytes,
                "percent_bytes": (transferred_bytes / total_bytes * 100.0) if total_bytes > 0 else 0.0,
                "counts": {
                    "pending": by_status.get("pending", {}).get("count", 0),
                    "in_progress": by_status.get("in_progress", {}).get("count", 0),
                    "completed": by_status.get("completed", {}).get("count", 0),
                    "failed": by_status.get("failed", {}).get("count", 0),
                    "skipped": by_status.get("skipped", {}).get("count", 0),
                },
                "bytes_last_24h": bytes_24h,
                "speed_bps": speed_bps,
                "eta_seconds": eta_seconds,
                "last_scan_completed_at": self.get_meta("last_scan_completed_at"),
                "scan_in_progress": self.get_meta("scan_in_progress") == "1",
                "engine_state": self.get_meta("engine_state", "idle"),
                "status_message": self.get_meta("status_message", ""),
                "source_provider": self.get_meta("source_provider", ""),
                "dest_provider": self.get_meta("dest_provider", ""),
            }
