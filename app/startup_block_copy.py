"""Windows startup snapshot under SQLite's rollback-journal SHARED lock.

The second handle is Windows-only. Closing it on POSIX may drop SQLite's
process-owned locks. Never cross SQLite's reserved locking byte range.
"""
from __future__ import annotations

import ctypes
import hashlib
import ntpath
import os
import sqlite3
from contextlib import contextmanager, suppress

from rem_card.app.local_replica_worker import _local_destination
from rem_card.app.replica_source_stamp import capture_source_stamp
from rem_card.app.role_admission import windows_created_ns


BLOCK_BYTES = 1024 * 1024
_PENDING_BYTE = 0x40000000


def enabled(source: str, destination: str, role: str) -> bool:
    if (os.name != "nt" or role not in {"doctor", "nurse"}
            or os.environ.get("REMCARD_STARTUP_BLOCK_COPY", "1") != "1"):
        return False
    network = ntpath.normpath(source)
    if not network.startswith("\\\\") or network.startswith(("\\\\?\\", "\\\\.\\")):
        return False
    drive, _ = ntpath.splitdrive(os.path.realpath(destination))
    return len(drive) == 2 and ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 3


@contextmanager
def _read_lock(conn, stage):
    if stage:
        stage("guarded_read")
    try:
        conn.execute("BEGIN")
        # BEGIN is deferred. Reading sqlite_master acquires the actual lock.
        conn.execute("SELECT rootpage FROM sqlite_master LIMIT 1").fetchone()
        yield
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        if stage:
            stage("guarded_release")


def _check_handle(handle, stamp):
    info = os.fstat(handle.fileno())
    identity = stamp["identity"]
    if (info.st_dev != identity["device"] or info.st_ino != identity["inode"]
            or windows_created_ns(info) != identity["created_ns"]
            or info.st_size != stamp["size"] or info.st_mtime_ns != stamp["mtime_ns"]):
        raise OSError("startup source file changed")


@contextmanager
def _candidate_writer(destination):
    # Never reclassify a source read error or a writer cancellation as a
    # local failure: only known local failures may admit without a snapshot.
    with _local_destination():
        writer = open(destination, "xb", buffering=0)
    try:
        yield writer
    except BaseException:
        with suppress(OSError):
            writer.close()
        raise
    else:
        with _local_destination():
            writer.close()


def _transfer(source, destination, stamp, page_size, check_writer, progress):
    size = stamp["size"]
    digest = hashlib.sha256()
    with open(source, "rb", buffering=0) as reader, _candidate_writer(destination) as writer:
        _check_handle(reader, stamp)
        for offset in range(0, size, BLOCK_BYTES):
            check_writer()
            length = min(BLOCK_BYTES, size - offset)
            data = reader.read(length)
            if len(data) != length:
                raise OSError("short startup source read")
            if not offset and hashlib.sha256(data[:100]).hexdigest() != stamp["header_sha256"]:
                raise OSError("startup source header changed")
            with _local_destination():
                if writer.write(data) != length:
                    raise OSError("short startup snapshot write")
            digest.update(data)
            progress((size - offset - length) // page_size, size // page_size)
        check_writer()
        _check_handle(reader, stamp)
    return digest.digest()


def copy_if_supported(conn: sqlite3.Connection, source: str, destination: str,
                      identity: dict, check_writer, progress, stage=None) -> bool:
    """False permits Backup API only before writing any candidate bytes."""
    if os.name != "nt" or not identity or conn.in_transaction:
        return False
    check_writer()
    with _read_lock(conn, stage):
        stamp = capture_source_stamp(conn, source)
        if stamp is None:
            return False
        if stamp["identity"] != identity:
            raise OSError("startup source replaced before copy")
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        if not (0 < stamp["size"] == pages * page_size < _PENDING_BYTE):
            return False
        digest = _transfer(source, destination, stamp, page_size, check_writer, progress)
        if not conn.in_transaction or capture_source_stamp(conn, source) != stamp:
            raise OSError("startup source changed during copy")
    # Release the central lock before all local checks and WAL conversion.
    with _local_destination(), open(destination, "rb") as candidate:
        verified = hashlib.file_digest(candidate, "sha256").digest()
    if verified != digest:
        raise OSError("startup snapshot digest mismatch")
    return True
