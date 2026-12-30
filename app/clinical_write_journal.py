"""Local, durable intents for clinical writes to the shared database."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from rem_card.app.db_access_classifier import classify_database_access
from rem_card.app.role_admission import file_identity


def is_sqlite_busy(exc: Exception) -> bool:
    if not isinstance(exc, sqlite3.Error):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return classify_database_access(exc).category == "locked_busy"


def _digest(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def database_key(path: str) -> str:
    return _digest(os.path.normcase(os.path.abspath(path)))


def database_generation(path: str) -> str:
    return _digest(file_identity(path))


def protect_payload(value: str) -> bytes:
    return protect_bytes(value.encode("utf-8"))


def protect_bytes(payload: bytes) -> bytes:
    if os.name == "nt":
        import win32crypt

        return win32crypt.CryptProtectData(payload, "RemCard", None, None, None, 1)
    return payload


def unprotect_payload(payload: bytes) -> str:
    return unprotect_bytes(payload).decode("utf-8")


def unprotect_bytes(payload: bytes) -> bytes:
    if os.name == "nt":
        import win32crypt

        _, payload = win32crypt.CryptUnprotectData(payload, None, None, None, 1)
    return payload


class ClinicalWriteJournal:
    def __init__(self, path: str | Path, source: str, role: str, *, defer_if_busy: bool = False):
        self.path = Path(path)
        self.source = database_key(source)
        self.role = role
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        self._schema_ready = False
        self._schema_lock = threading.Lock()
        try:
            with self._connect(timeout=0 if defer_if_busy else 0.25):
                pass
        except sqlite3.Error as exc:
            # Keep the original role, source and coordinator. Intake or recovery
            # will finish initialization on its own worker when the lock clears.
            if not defer_if_busy or not is_sqlite_busy(exc):
                raise

    def _ensure_schema(self, conn):
        with self._schema_lock:
            if self._schema_ready:
                return
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS clinical_write_intents (
                    sequence INTEGER PRIMARY KEY,
                    operation_id TEXT NOT NULL UNIQUE,
                    source TEXT NOT NULL,
                    generation TEXT NOT NULL,
                    role TEXT NOT NULL,
                    description TEXT NOT NULL,
                    payload BLOB NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending',
                    retryable INTEGER NOT NULL DEFAULT 0,
                    accepted_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS clinical_write_intent_scope "
                "ON clinical_write_intents(source, role, sequence)"
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS order_write_projections (
                       operation_id TEXT PRIMARY KEY, source TEXT NOT NULL, role TEXT NOT NULL,
                       generation TEXT NOT NULL, payload BLOB NOT NULL, recorded_at REAL NOT NULL
                   )"""
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS order_write_projection_scope "
                "ON order_write_projections(source, role, recorded_at)"
            )
            self._schema_ready = True

    def store_order_projection(self, operation_id, generation, payload):
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO order_write_projections VALUES (?, ?, ?, ?, ?, ?)",
                (operation_id, self.source, self.role, generation, protect_payload(payload), now),
            )

    def prune_order_projections(self, operation_id):
        # Keep parents while any other intent could still depend on them.
        with self._connect() as conn:
            conn.execute(
                """DELETE FROM order_write_projections
                   WHERE source=? AND role=? AND recorded_at < ? AND NOT EXISTS (
                       SELECT 1 FROM clinical_write_intents WHERE source=? AND role=? AND operation_id<>?
                   )""",
                (self.source, self.role, time.time() - 7 * 86400, self.source, self.role, operation_id),
            )

    def read_order_projection(self, operation_id, generation):
        with self._connect() as conn:
            row = conn.execute(
                """SELECT payload FROM order_write_projections
                   WHERE operation_id=? AND source=? AND role=? AND generation=?""",
                (operation_id, self.source, self.role, generation),
            ).fetchone()
        return unprotect_payload(row["payload"]) if row else None

    @contextmanager
    def _connect(self, *, timeout=0.25):
        if os.name != "nt":
            descriptor = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(descriptor)
        conn = sqlite3.connect(self.path, timeout=timeout, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA secure_delete=ON")
            if not self._schema_ready:
                self._ensure_schema(conn)
            yield conn
        finally:
            conn.close()

    def record(self, operation_id: str, generation: str, description: str, payload: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO clinical_write_intents
                    (operation_id, source, generation, role, description, payload, accepted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (operation_id, self.source, generation, self.role, description,
                 protect_payload(payload), time.time()),
            )

    def read(self, operation_id: str | None = None) -> list[dict]:
        query = "SELECT * FROM clinical_write_intents WHERE source=? AND role=?"
        params = (self.source, self.role)
        if operation_id is not None:
            query += " AND operation_id=?"
            params += (operation_id,)
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(query + " ORDER BY sequence", params)]

    def transition(self, operation_id: str, state: str, *, retryable: bool = False) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE clinical_write_intents SET state=?, retryable=? "
                "WHERE operation_id=? AND source=? AND role=?",
                (state, int(retryable), operation_id, self.source, self.role),
            )

    def retry_failed(self, operation_id: str, *, allow_pending: bool = False) -> bool:
        eligible = "(state='failed' AND retryable=1)"
        if allow_pending:
            eligible = f"({eligible} OR state='pending')"
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE clinical_write_intents SET state='pending', retryable=0 "
                f"WHERE operation_id=? AND source=? AND role=? AND {eligible}",
                (operation_id, self.source, self.role),
            )
            return cursor.rowcount == 1

    def remove(self, operation_id: str, *, only_resolved: bool = False, allow_pending: bool = False) -> bool:
        query = "DELETE FROM clinical_write_intents WHERE operation_id=? AND source=? AND role=?"
        if only_resolved:
            states = "'failed', 'validation_rejected', 'conflict', 'dependency_abandoned'"
            if allow_pending:
                states += ", 'pending'"
            query += f" AND state IN ({states})"
        with self._connect() as conn:
            return conn.execute(query, (operation_id, self.source, self.role)).rowcount == 1
