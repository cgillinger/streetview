"""
state.py — tiny SQLite store so the pipeline is idempotent and restart-safe.

Two things must survive a crash / container restart:
  1. Which input files we've already processed  -> don't re-upload (acceptance #6).
  2. Which sequences are uploaded but not yet PROCESSED -> poll later
     (--refresh-status), persisting failureReason when Google finally answers.

We key processed inputs by content hash, not filename: a file dropped, removed,
and dropped again under the same name is the same tour; a different file reusing
an old name is not. Hash is a cheap size+head+tail sample (a full 1 GB sha256 on
every watch event is wasteful and unnecessary for this).

SQLite over JSON: concurrent watcher + --refresh-status runs touch the same
store; SQLite's locking keeps that honest. One file, no server.
"""
from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS inputs (
    file_hash   TEXT PRIMARY KEY,
    source_name TEXT NOT NULL,
    status      TEXT NOT NULL,          -- processing | uploaded | done | failed
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    error       TEXT
);
CREATE TABLE IF NOT EXISTS sequences (
    sequence_id    TEXT PRIMARY KEY,
    file_hash      TEXT NOT NULL,
    segment_index  INTEGER NOT NULL,
    status         TEXT NOT NULL,       -- PENDING | PROCESSING | PROCESSED | FAILED
    failure_reason TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    FOREIGN KEY (file_hash) REFERENCES inputs(file_hash)
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def file_fingerprint(path: str | Path, sample: int = 1 << 20) -> str:
    """Cheap, stable identity for a large file: size + first/last `sample` bytes.
    Avoids hashing a full gigabyte on every watch event while still being
    effectively collision-free for real-world camera output."""
    p = Path(path)
    size = p.stat().st_size
    h = hashlib.sha256()
    h.update(str(size).encode())
    with p.open("rb") as f:
        h.update(f.read(sample))
        if size > sample:
            f.seek(max(0, size - sample))
            h.update(f.read(sample))
    return h.hexdigest()


class State:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(_SCHEMA)

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ---- inputs ----------------------------------------------------------

    def already_processed(self, file_hash: str) -> bool:
        """True if this input reached a terminal-enough state that re-running
        would double-upload. 'processing' counts: a half-finished run is the
        watcher's job to resume via --refresh-status, not to start over."""
        with self._conn() as c:
            row = c.execute(
                "SELECT status FROM inputs WHERE file_hash = ?", (file_hash,)
            ).fetchone()
        return row is not None and row["status"] in ("processing", "uploaded", "done")

    def start_input(self, file_hash: str, source_name: str) -> None:
        now = _now()
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO inputs "
                "(file_hash, source_name, status, created_at, updated_at, error) "
                "VALUES (?, ?, 'processing', "
                "  COALESCE((SELECT created_at FROM inputs WHERE file_hash = ?), ?), "
                "  ?, NULL)",
                (file_hash, source_name, file_hash, now, now),
            )

    def set_input_status(self, file_hash: str, status: str, error: str | None = None) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE inputs SET status = ?, error = ?, updated_at = ? WHERE file_hash = ?",
                (status, error, _now(), file_hash),
            )

    # ---- sequences -------------------------------------------------------

    def add_sequence(self, sequence_id: str, file_hash: str, segment_index: int,
                     status: str = "PENDING") -> None:
        now = _now()
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO sequences "
                "(sequence_id, file_hash, segment_index, status, failure_reason, "
                " created_at, updated_at) VALUES (?, ?, ?, ?, NULL, ?, ?)",
                (sequence_id, file_hash, segment_index, status, now, now),
            )

    def set_sequence_status(self, sequence_id: str, status: str,
                            failure_reason: str | None = None) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE sequences SET status = ?, failure_reason = ?, updated_at = ? "
                "WHERE sequence_id = ?",
                (status, failure_reason, _now(), sequence_id),
            )

    def pending_sequences(self) -> list[sqlite3.Row]:
        """Sequences not yet in a terminal state — what --refresh-status polls."""
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM sequences WHERE status NOT IN ('PROCESSED', 'FAILED') "
                "ORDER BY created_at"
            ).fetchall()

    def all_sequences(self) -> list[sqlite3.Row]:
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM sequences ORDER BY created_at"
            ).fetchall()


if __name__ == "__main__":
    import sys
    st = State(sys.argv[1] if len(sys.argv) > 1 else "state/pipeline.db")
    print("sequences:")
    for r in st.all_sequences():
        print(f"  {r['sequence_id']}  seg{r['segment_index']}  {r['status']}"
              f"  {r['failure_reason'] or ''}")
