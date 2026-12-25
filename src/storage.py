from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time
from typing import Any
import uuid

DEFAULT_DB_PATH = Path.home() / ".download_booster" / "state.db"

_ALLOWED_DOWNLOAD_FIELDS = frozenset(
    {
        "url",
        "dest_path",
        "temp_path",
        "total_size",
        "etag",
        "last_modified",
        "status",
        "priority",
        "category",
        "speed_limit_bps",
        "headers_json",
    }
)


def serialize_headers(headers: Mapping[str, str] | None) -> str | None:
    if headers is None:
        return None
    cleaned = {
        str(key).strip(): str(value)
        for key, value in headers.items()
        if str(key).strip()
    }
    if not cleaned:
        return None
    return json.dumps(cleaned, sort_keys=True)


def deserialize_headers(headers_json: str | None) -> dict[str, str] | None:
    if not headers_json:
        return None
    try:
        parsed = json.loads(headers_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    cleaned = {
        str(key).strip(): str(value)
        for key, value in parsed.items()
        if str(key).strip()
    }
    return cleaned or None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(slots=True)
class DownloadRecord:
    id: str
    url: str
    dest_path: str
    temp_path: str
    total_size: int | None
    etag: str | None
    last_modified: str | None
    status: str
    created_at: str
    updated_at: str
    priority: int = 0
    category: str = "General"
    speed_limit_bps: int | None = None
    headers_json: str | None = None

    @property
    def headers(self) -> dict[str, str] | None:
        return deserialize_headers(self.headers_json)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> DownloadRecord:
        return cls(
            id=row["id"],
            url=row["url"],
            dest_path=row["dest_path"],
            temp_path=row["temp_path"],
            total_size=row["total_size"],
            etag=row["etag"],
            last_modified=row["last_modified"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            priority=row["priority"],
            category=row["category"],
            speed_limit_bps=row["speed_limit_bps"],
            headers_json=row["headers_json"] if "headers_json" in row.keys() else None,
        )


@dataclass(slots=True)
class SegmentRecord:
    id: int
    download_id: str
    start_byte: int
    end_byte: int
    current_offset: int
    status: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> SegmentRecord:
        return cls(
            id=row["id"],
            download_id=row["download_id"],
            start_byte=row["start_byte"],
            end_byte=row["end_byte"],
            current_offset=row["current_offset"],
            status=row["status"],
        )


class StateStore:
    """SQLite (WAL mode) persistence store for downloads and segments."""

    def __init__(
        self,
        db_path: str | Path = DEFAULT_DB_PATH,
        *,
        checkpoint_interval: float = 0.5,
    ) -> None:
        if checkpoint_interval < 0:
            raise ValueError("checkpoint_interval must be non-negative")

        raw_path = str(db_path)
        self.db_path: str | Path = db_path
        if raw_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(raw_path)
        self._conn.row_factory = sqlite3.Row
        self.checkpoint_interval = checkpoint_interval
        self._pending_checkpoints: dict[int, tuple[int, str]] = {}
        self._last_flush = time.monotonic()
        self._closed = False

        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS downloads (
                    id TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    dest_path TEXT NOT NULL,
                    temp_path TEXT NOT NULL,
                    total_size INTEGER,
                    etag TEXT,
                    last_modified TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 0,
                    category TEXT NOT NULL DEFAULT 'General',
                    speed_limit_bps INTEGER,
                    headers_json TEXT
                )
                """
            )
            self._migrate_downloads_table()
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_downloads_status_priority
                ON downloads(status, priority DESC, created_at ASC)
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS segments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    download_id TEXT NOT NULL,
                    start_byte INTEGER NOT NULL,
                    end_byte INTEGER NOT NULL,
                    current_offset INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    FOREIGN KEY (download_id) REFERENCES downloads(id) ON DELETE CASCADE
                )
                """
            )
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_segments_download_id
                ON segments(download_id)
                """
            )

    def _migrate_downloads_table(self) -> None:
        existing_columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(downloads)").fetchall()
        }
        migrations: tuple[tuple[str, str], ...] = (
            ("priority", "INTEGER NOT NULL DEFAULT 0"),
            ("category", "TEXT NOT NULL DEFAULT 'General'"),
            ("speed_limit_bps", "INTEGER"),
            ("headers_json", "TEXT"),
        )
        for column_name, column_def in migrations:
            if column_name not in existing_columns:
                self._conn.execute(
                    f"ALTER TABLE downloads ADD COLUMN {column_name} {column_def}"
                )

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.flush_checkpoints(force=True)
        except sqlite3.Error:
            pass
        self._conn.close()
        self._closed = True

    def create_download(
        self,
        *,
        url: str,
        dest_path: str | Path,
        temp_path: str | Path,
        total_size: int | None,
        etag: str | None = None,
        last_modified: str | None = None,
        status: str = "downloading",
        download_id: str | None = None,
        priority: int = 0,
        category: str = "General",
        speed_limit_bps: int | None = None,
        headers: Mapping[str, str] | None = None,
        headers_json: str | None = None,
    ) -> DownloadRecord:
        record_id = download_id or uuid.uuid4().hex[:12]
        now = _utc_now()
        resolved_headers_json = (
            headers_json if headers_json is not None else serialize_headers(headers)
        )
        record = DownloadRecord(
            id=record_id,
            url=url,
            dest_path=str(dest_path),
            temp_path=str(temp_path),
            total_size=total_size,
            etag=etag,
            last_modified=last_modified,
            status=status,
            created_at=now,
            updated_at=now,
            priority=priority,
            category=category,
            speed_limit_bps=speed_limit_bps,
            headers_json=resolved_headers_json,
        )
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO downloads (
                    id, url, dest_path, temp_path, total_size,
                    etag, last_modified, status, created_at, updated_at,
                    priority, category, speed_limit_bps, headers_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.url,
                    record.dest_path,
                    record.temp_path,
                    record.total_size,
                    record.etag,
                    record.last_modified,
                    record.status,
                    record.created_at,
                    record.updated_at,
                    record.priority,
                    record.category,
                    record.speed_limit_bps,
                    record.headers_json,
                ),
            )
        return record

    def get_download(self, download_id: str) -> DownloadRecord | None:
        row = self._conn.execute(
            "SELECT * FROM downloads WHERE id = ?",
            (download_id,),
        ).fetchone()
        return DownloadRecord.from_row(row) if row is not None else None

    def list_downloads(self, *, status: str | None = None) -> list[DownloadRecord]:
        if status is not None:
            rows = self._conn.execute(
                "SELECT * FROM downloads WHERE status = ? ORDER BY created_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM downloads ORDER BY created_at DESC"
            ).fetchall()
        return [DownloadRecord.from_row(row) for row in rows]

    def update_download(self, download_id: str, **fields: Any) -> None:
        if not fields:
            return
        invalid = set(fields) - _ALLOWED_DOWNLOAD_FIELDS
        if invalid:
            names = ", ".join(sorted(invalid))
            raise ValueError(f"Unsupported download field(s): {names}")

        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            if key in {"dest_path", "temp_path"} and isinstance(value, Path):
                value = str(value)
            assignments.append(f"{key} = ?")
            values.append(value)

        assignments.append("updated_at = ?")
        values.append(_utc_now())
        values.append(download_id)

        with self._conn:
            self._conn.execute(
                f"UPDATE downloads SET {', '.join(assignments)} WHERE id = ?",
                values,
            )

    def delete_download(self, download_id: str) -> bool:
        existing = self._conn.execute(
            "SELECT id FROM segments WHERE download_id = ?",
            (download_id,),
        ).fetchall()
        for row in existing:
            self._pending_checkpoints.pop(row["id"], None)

        with self._conn:
            cursor = self._conn.execute(
                "DELETE FROM downloads WHERE id = ?",
                (download_id,),
            )
        return cursor.rowcount > 0

    def list_queued_downloads(self) -> list[DownloadRecord]:
        rows = self._conn.execute(
            """
            SELECT * FROM downloads
            WHERE status = 'queued'
            ORDER BY priority DESC, created_at ASC, rowid ASC
            """
        ).fetchall()
        return [DownloadRecord.from_row(row) for row in rows]

    def next_queued_download(self) -> DownloadRecord | None:
        row = self._conn.execute(
            """
            SELECT * FROM downloads
            WHERE status = 'queued'
            ORDER BY priority DESC, created_at ASC, rowid ASC
            LIMIT 1
            """
        ).fetchone()
        return DownloadRecord.from_row(row) if row is not None else None

    def create_segments(
        self,
        download_id: str,
        ranges: Sequence[tuple[int, int]],
        *,
        status: str = "pending",
    ) -> list[SegmentRecord]:
        if not ranges:
            return []
        rows = [(download_id, start, end, start, status) for start, end in ranges]
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO segments (download_id, start_byte, end_byte, current_offset, status)
                VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )
            self._conn.execute(
                "UPDATE downloads SET updated_at = ? WHERE id = ?",
                (_utc_now(), download_id),
            )
        return self.get_segments(download_id)

    def replace_segments(
        self,
        download_id: str,
        ranges: Sequence[tuple[int, int]],
        *,
        status: str = "pending",
    ) -> list[SegmentRecord]:
        existing = self._conn.execute(
            "SELECT id FROM segments WHERE download_id = ?",
            (download_id,),
        ).fetchall()
        for row in existing:
            self._pending_checkpoints.pop(row["id"], None)

        rows = [(download_id, start, end, start, status) for start, end in ranges]
        with self._conn:
            self._conn.execute(
                "DELETE FROM segments WHERE download_id = ?",
                (download_id,),
            )
            if rows:
                self._conn.executemany(
                    """
                    INSERT INTO segments (download_id, start_byte, end_byte, current_offset, status)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    rows,
                )
            self._conn.execute(
                "UPDATE downloads SET updated_at = ? WHERE id = ?",
                (_utc_now(), download_id),
            )
        return self.get_segments(download_id)

    def get_segments(self, download_id: str) -> list[SegmentRecord]:
        rows = self._conn.execute(
            """
            SELECT * FROM segments
            WHERE download_id = ?
            ORDER BY start_byte ASC, id ASC
            """,
            (download_id,),
        ).fetchall()
        return [SegmentRecord.from_row(row) for row in rows]

    def checkpoint_segments(
        self,
        updates: Sequence[tuple[int, int, str]],
        *,
        download_id: str | None = None,
    ) -> int:
        if not updates:
            return 0
        params = [(offset, status, seg_id) for seg_id, offset, status in updates]
        with self._conn:
            self._conn.executemany(
                "UPDATE segments SET current_offset = ?, status = ? WHERE id = ?",
                params,
            )
            if download_id is not None:
                self._conn.execute(
                    "UPDATE downloads SET updated_at = ? WHERE id = ?",
                    (_utc_now(), download_id),
                )
        return len(updates)

    def queue_checkpoint(self, segment_id: int, current_offset: int, status: str) -> None:
        self._pending_checkpoints[segment_id] = (current_offset, status)

    def flush_checkpoints(
        self,
        *,
        download_id: str | None = None,
        force: bool = False,
    ) -> int:
        if not self._pending_checkpoints:
            return 0
        now = time.monotonic()
        if not force and (now - self._last_flush) < self.checkpoint_interval:
            return 0
        batch = [
            (seg_id, offset, status)
            for seg_id, (offset, status) in self._pending_checkpoints.items()
        ]
        self._pending_checkpoints.clear()
        count = self.checkpoint_segments(batch, download_id=download_id)
        self._last_flush = now
        return count

    def split_segment(
        self,
        *,
        download_id: str,
        segment_id: int,
        new_end_byte: int,
        current_offset: int,
        split_start: int,
        split_end: int,
        new_status: str = "downloading",
    ) -> SegmentRecord:
        self._pending_checkpoints.pop(segment_id, None)
        now = _utc_now()
        with self._conn:
            self._conn.execute(
                "UPDATE segments SET end_byte = ?, current_offset = ? WHERE id = ?",
                (new_end_byte, current_offset, segment_id),
            )
            cursor = self._conn.execute(
                """
                INSERT INTO segments (download_id, start_byte, end_byte, current_offset, status)
                VALUES (?, ?, ?, ?, ?)
                """,
                (download_id, split_start, split_end, split_start, new_status),
            )
            new_id = int(cursor.lastrowid)
            self._conn.execute(
                "UPDATE downloads SET updated_at = ? WHERE id = ?",
                (now, download_id),
            )
        return SegmentRecord(
            id=new_id,
            download_id=download_id,
            start_byte=split_start,
            end_byte=split_end,
            current_offset=split_start,
            status=new_status,
        )
