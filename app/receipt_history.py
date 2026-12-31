"""A bounded append journal for runtime_write_receipts, inside the writer transaction.

The replica already reconciles meta atomically with the data, with triggers
disabled on its private candidate. Never order receipts by UUID, time or rowid.
"""
from __future__ import annotations

import re
import sqlite3

TABLE = "runtime_write_receipts"
WINDOW = 64
_SEQ = "receipt_history_seq"
_PREFIX = "receipt_history_"
_SLOTS = WINDOW + 1
_CURRENT = f"(SELECT value FROM meta WHERE key='{_SEQ}')"
# Each position has a fresh identity, including on divergent copies of a DB.
# A barrier at the current position invalidates both that position and any
# earlier starting point. REPLACE need not fire DELETE with recursive triggers off.
_BARRIER = f"""UPDATE meta SET value={_CURRENT} || ':b' || hex(randomblob(16))
            WHERE key='{_PREFIX}' || ({_CURRENT} % {_SLOTS});"""
_REPLACE = f"""WHEN EXISTS (SELECT 1 FROM {TABLE} WHERE operation_id=NEW.operation_id)
        OR EXISTS (SELECT 1 FROM {TABLE} WHERE rowid=NEW.rowid)"""
TRIGGERS = {
    f"trg_receipt_history_{name}": f"""CREATE TRIGGER trg_receipt_history_{name}
        {event} ON {TABLE} {condition}
        BEGIN
            {_BARRIER}
        END"""
    for name, event, condition in (
        ("update", "AFTER UPDATE", ""),
        ("delete", "AFTER DELETE", ""),
        ("replace", "BEFORE INSERT", _REPLACE),
    )
}
TRIGGERS["trg_receipt_history_insert"] = f"""CREATE TRIGGER trg_receipt_history_insert
    AFTER INSERT ON {TABLE}
    BEGIN
        UPDATE meta SET value=value+1 WHERE key='{_SEQ}';
        INSERT INTO meta(key,value)
        SELECT '{_PREFIX}' || (value % {_SLOTS}),
            value || ':' || CASE WHEN typeof(NEW.operation_id)='text' AND length(CAST(NEW.operation_id AS BLOB)) BETWEEN 1 AND 256
                 THEN 'r' || hex(randomblob(16)) || NEW.operation_id
                 ELSE 'b' || hex(randomblob(16)) END
        FROM meta WHERE key='{_SEQ}'
        ON CONFLICT(key) DO UPDATE SET value=CASE
            WHEN CAST(meta.value AS INTEGER) >= CAST(excluded.value AS INTEGER)
            THEN {_CURRENT} || ':b' || hex(randomblob(16))
            ELSE excluded.value END;
    END"""


def install(conn: sqlite3.Connection) -> None:
    existing = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    for name, sql in TRIGGERS.items():
        if name in existing:
            conn.execute(f'DROP TRIGGER "{name}"')
        conn.execute(sql)
    conn.execute("DELETE FROM meta WHERE key GLOB 'receipt_history_[0-9]*'")
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,0)", (_SEQ,))
    conn.execute("INSERT INTO meta(key,value) VALUES (?, '0:b' || hex(randomblob(16)))", (_PREFIX + "0",))


def _journal(conn: sqlite3.Connection) -> dict[int, str] | None:
    # Check absolute positions as well as slots. A rewound counter must not
    # silently certify a previous generation still present in the ring.
    rows = dict(conn.execute(
        "SELECT key,value FROM meta WHERE key GLOB 'receipt_history_*' LIMIT ?", (_SLOTS + 2,)
    ))
    seq = rows.pop(_SEQ, None)
    if type(seq) is not int or seq < 0 or len(rows) != min(seq + 1, _SLOTS):
        return None
    entries = {}
    for i in range(max(0, seq - WINDOW), seq + 1):
        value = rows.get(_PREFIX + str(i % _SLOTS))
        if not isinstance(value, str) or not value.startswith(f"{i}:"):
            return None
        token = value.partition(":")[2]
        if not re.fullmatch(r"b[0-9A-F]{32}|r[0-9A-F]{32}.{1,256}", token, re.DOTALL):
            return None
        entries[i] = token
    return entries


def appended_ids(source, local, limit: int) -> set[str] | None:
    """Return None on any unproven prefix. The caller then compares all rows."""
    from rem_card.app.db_wait_diagnostics import replica_read_step

    with replica_read_step(TABLE, "local", "tail"):
        before = _journal(local)
    with replica_read_step(TABLE, "central", "tail"):
        after = _journal(source)
    if not before or not after:
        return None
    start = max(before)
    if after.get(start) != before[start] or max(after) - start > limit:
        return None
    tail = [entry for i, entry in after.items() if i > start]
    ids = {entry[33:] for entry in tail if entry.startswith("r")}
    if len(ids) != len(tail):
        return None
    if ids:
        sql = f"SELECT operation_id FROM {TABLE} WHERE operation_id IN ({','.join('?' for _ in ids)})"
        with replica_read_step(TABLE, "local", "tail"):
            if local.execute(sql, tuple(ids)).fetchone():
                return None
        with replica_read_step(TABLE, "central", "tail"):
            if {r[0] for r in source.execute(sql, tuple(ids))} != ids:
                return None
    return ids
