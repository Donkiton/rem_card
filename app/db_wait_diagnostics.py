"""Bounded observation only: no SQL, lock takeover, retries or UI notifications."""
from __future__ import annotations

import ctypes
import functools
import hashlib
import logging
import os
import re
import socket
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from importlib import import_module
from rem_card.app import sqlite_connection_diagnostics as connection_lifetimes
from rem_card.app.incident_diagnostics import tick_ns

THRESHOLD_SEC = 0.5
REPLICA_THRESHOLD_SEC = 1.0
SNAPSHOT_INTERVAL_SEC = 60.0
MAX_ACTIVE = 128
MAX_READ_CANDIDATES = 4
MAX_DATABASE_SNAPSHOTS = 8
_REPLICA_TABLES = frozenset("""
    change_log meta sync_applied_ops runtime_write_receipts schema_migrations
    patients admissions beds operations ivl_episodes transfusions clinical_events
    devices respiratory_support lab_data drugs vitals vital_settings fluids orders
    administrations patient_status_events order_audit_log procedures lab_orders
    procedure_consents procedure_cvc procedure_lumbar_puncture procedure_transfusion
    medical_audit_log diet_templates diet_plan diet_plan_versions oral_intake_events operating_tables
""".split())
_REPLICA_STEPS = frozenset("""
    select fetch prefix events size bounds count ordered_select schema apply tail
""".split())
_REPLICA_STAGES = frozenset("""
    replica_lease_wait replica_lease_acquire replica_snapshot replica_snapshot_gate_acquire
    replica_central_probe replica_central_open replica_state_read replica_backup
    replica_checkpoint replica_quick_check replica_fsync replica_snapshot_gate_release
    replica_lease_release replica_delta_collect replica_delta_local_clone replica_delta_apply
    replica_delta_quick_check replica_delta_fsync replica_delta_source_probe replica_delta_baseline
    replica_delta_source_stamp replica_delta_local_open replica_delta_verify replica_delta_checkpoint
    replica_source_stamp replica_file_identity replica_local_state
    connection_uri sqlite_connect connection_configure configure_mutex_wait row_factory
    casefold_function pragma_foreign_keys pragma_query_only pragma_journal_mode pragma_synchronous
    pragma_temp_store pragma_cache_size pragma_mmap_size pragma_busy_timeout pragma_worker_busy_timeout
""".split())
_lock = threading.RLock()
_active = {}
_thread = None
_last_snapshot = float('-inf')
_SESSION_ID = uuid.uuid4().hex
try:
    _HOST = socket.gethostname()
except OSError:
    _HOST = os.getenv("COMPUTERNAME", "unknown")


def identity():
    return dict(pid=os.getpid(), host=_HOST,
                role=_source(os.environ.get('REMCARD_UI_ROLE')), session_id=_SESSION_ID)


def _resource(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:16] if value else ''


def _emit(event, payload):
    try:
        import json
        from rem_card.app import incident_diagnostics
        try:
            payload["incident"] = incident_diagnostics.context()
            payload["incident"]["incident_id"] = uuid.uuid4().hex
            incident_diagnostics.count("db_wait_events")
        except Exception:
            pass
        if not logging.getLogger('RemCard.DBWait').hasHandlers():
            # Spawned DB workers also need persistent local logs. Configure
            # the existing logger lazily, only when there is an event to save.
            import_module('rem_card.app.logger')
        logging.getLogger('RemCard.DBWait').warning(
            '%s %s', event, json.dumps(payload, ensure_ascii=True, separators=(',', ':'))
        )
    except Exception:
        pass  # Diagnostics must not alter a clinical operation.


def _source(value):
    # Caller descriptions can include patient IDs or text. Keep only an
    # operation family, never SQL, parameters, exception text or frame locals.
    family = str(value or 'unknown').split(':', 1)[0]
    return family if re.fullmatch(r'[a-zA-Z_]{1,64}', family) else 'other'


class ReplicaWorkerTrace(ctypes.Structure):
    """Single writer, best-effort snapshot. No lock can survive a killed worker."""

    _fields_ = [
        ("sequence", ctypes.c_uint64), ("sync_id", ctypes.c_char * 33),
        ("stage", ctypes.c_char * 65), ("started_ns", ctypes.c_uint64),
        ("table", ctypes.c_char * 48), ("side", ctypes.c_char * 12),
        ("step", ctypes.c_char * 32),
        ("probe", ctypes.c_char * 16), ("probe_started_ns", ctypes.c_uint64),
    ]

    @classmethod
    def create(cls, context):
        try:
            return context.RawValue(cls)
        except Exception:
            return None  # Diagnostics must not prevent a sync on a restricted host.

    def publish(self, sync_id, stage, started_ns=0, table="", side="", step=""):
        # A concurrent reader discards an unfinished or changing sample. Never
        # wait for the worker and never send a message for each fetched batch.
        self.sequence |= 1
        self.sync_id = sync_id.encode("ascii")
        self.stage = stage.encode("ascii") if stage in _REPLICA_STAGES else b"other"
        self.started_ns = started_ns
        self.table = _table_label(table).encode("ascii")
        self.side = side.encode("ascii") if side in ("central", "local") else b"other"
        self.step = (step if step in _REPLICA_STEPS else "other").encode("ascii") if step else b""
        self.sequence += 1

    def snapshot(self, sync_id):
        try:
            seq = self.sequence
            if seq % 2 or self.sync_id != sync_id.encode("ascii"):
                return {}
            result = {"worker_stage": self.stage.decode("ascii")}
            now = tick_ns()
            if self.step:
                result.update(replica_table=self.table.decode("ascii"), replica_side=self.side.decode("ascii"),
                              replica_step=self.step.decode("ascii"),
                              replica_step_ms=round(max(0, now - self.started_ns) / 1e6, 3))
            if self.probe:
                result.update(replica_probe=self.probe.decode("ascii"),
                              replica_probe_ms=round(max(0, now - self.probe_started_ns) / 1e6, 3))
            return result if seq == self.sequence else {}
        except Exception:
            return {}


@contextmanager
def replica_probe(name):
    """Distinguish a metadata probe in SQLite's progress handler from a blocked SQL read."""
    op = current_operation()
    trace = getattr(op, "replica_trace", None)
    if not isinstance(trace, ReplicaWorkerTrace):
        yield
        return
    trace.sequence += 1
    trace.probe_started_ns = tick_ns()
    trace.probe = name.encode("ascii") if name in ("writer", "rotation") else b"other"
    trace.sequence += 1
    try:
        yield
    finally:
        trace.sequence += 1
        trace.probe = b""
        trace.sequence += 1


class Operation:
    def __init__(self, source, resource='', stage='running', connection=None, database='', mutex=None):
        self.id = uuid.uuid4().hex
        self.started = time.monotonic()
        self.payload = dict(
            operation_id=self.id, thread_id=threading.get_ident(),
            source=_source(source), stage=stage, retries=0,
            resource=_resource(resource), database_resource=connection_lifetimes.canonical_resource(database or resource),
            started_at=datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
            stage_history=[], **identity(),
        )
        self.started_ns = tick_ns()
        self.stage_started = self.started
        self.stage_started_ns = self.started_ns
        self.last_snapshot = float("-inf")
        self.replica_trace = None
        self._connection_key = None
        if mutex is not None:
            self.payload['mutex_id'] = f'{_SESSION_ID}:{id(mutex):x}'
        if connection is not None:
            self.bind_connection(connection)

    def stage(self, value):
        with _lock:
            now = time.monotonic()
            if value == 'rollback' and self.payload['stage'] in ('commit', 'sqlite_commit_wait'):
                # Preserve the already tracked readers before rollback releases
                # this failed COMMIT. This also covers errors below five seconds.
                _attach_read_candidates(self.payload, self, now, 'commit_failure')
            history = self.payload['stage_history']
            tick = tick_ns()
            history.append(dict(stage=self.payload['stage'],
                                elapsed_ms=round(max(0, tick-self.stage_started_ns)/1e6, 3)))
            self.stage_started_ns = tick
            del history[:-16]
            self.payload['stage'] = value
            if value in ('connection_guard_held', 'central_io_held') and 'mutex_id' in self.payload:
                self.payload['held_mutex_stage'] = value
            self.stage_started = now
            if self.replica_trace is not None:
                self.publish_replica_step()

    def publish_replica_step(self, *, phase=None, **step):
        if self.replica_trace is not None:
            try:
                self.replica_trace.publish(self.payload["sync_id"], phase or self.payload["stage"], **step)
            except Exception:
                self.replica_trace = None

    def bind_connection(self, connection):
        # Identity only: never execute SQL or inspect a connection from the watcher.
        with _lock:
            self._connection_key = id(connection)
            self.payload['connection_id'] = f'{_SESSION_ID}:{id(connection):x}'
            token = connection_lifetimes.connection_token(connection)
            if token is not None:
                self.payload['connection_token'] = token

    def set_write_step(self, step):
        with _lock:
            previous = self.payload.pop('write_step', None)
            if step is not None:
                self.payload['write_step'] = step
            return previous

    def worker(self, pid):
        with _lock:
            self.payload['worker_pid'] = pid

    def retry(self):
        with _lock:
            self.payload['retries'] += 1


def mark_stage(stage):
    with _lock:
        current = [op for op in _active.values() if op.payload['thread_id'] == threading.get_ident()]
        if current:
            current[-1].stage(stage)


def mark_retry():
    with _lock:
        current = [op for op in _active.values() if op.payload['thread_id'] == threading.get_ident()]
        if current:
            current[-1].retry()


def bind_connection(connection):
    with _lock:
        current = [op for op in _active.values() if op.payload['thread_id'] == threading.get_ident()]
        if current:
            current[-1].bind_connection(connection)


def current_context():
    """Small safe signature for existing lock metadata and metric events."""
    with _lock:
        current = [op for op in _active.values() if op.payload['thread_id'] == threading.get_ident()]
        result = identity()
        for op in current:
            for key in ('operation_id', 'connection_id', 'started_at'):
                if key in op.payload:
                    result[key] = op.payload[key]
        return result


def statement_identity():
    """Only these two IDs are needed on the per-statement hot path."""
    tid = threading.get_ident()
    with _lock:
        for op in reversed(_active.values()):
            if op.payload["thread_id"] == tid:
                return {"owner_operation_id": op.id, "operation_session_id": _SESSION_ID}
    return {"owner_operation_id": "", "operation_session_id": _SESSION_ID}


def current_operation():
    tid = threading.get_ident()
    with _lock:
        for op in reversed(_active.values()):
            if op.payload["thread_id"] == tid:
                return op
    return None


def mark_replica_phase(phase):
    """Track fine-grained phases without truncating the bounded stage history."""
    op = current_operation()
    if getattr(op, "replica_trace", None) is not None:
        op.publish_replica_step(phase=phase)


def active_summary(*, unavailable=None):
    # Incident collection can run on the GUI thread or in the watchdog.
    if not _lock.acquire(blocking=False):
        return [] if unavailable is None else unavailable
    try:
        now = time.monotonic()
        return [dict(operation_id=op.id, source=op.payload["source"], stage=_source(op.payload["stage"]),
                     thread_id=op.payload["thread_id"], elapsed_ms=round((now-op.started)*1000))
                for op in list(_active.values())[:12]]
    finally:
        _lock.release()


def _table_label(table):
    return table if table in _REPLICA_TABLES else "other"


def _table_key(table):
    return table if table in _REPLICA_TABLES else "other_" + _resource(table)


def replica_counts(table, **values):
    op = current_operation()
    if op is not None and op.payload["source"] == "replica_snapshot":
        with _lock:
            rows = op.payload.setdefault("replica_tables", {})
            row = rows.setdefault(_table_key(table), {})
            row.update(values)
            if "elapsed_ms" in values:
                sql_ms = sum(v for k, v in row.items() if k.startswith(("local_", "central_")) and k.endswith("_ms"))
                row["compare_and_prepare_ms"] = round(max(0, values["elapsed_ms"] - sql_ms), 3)


@contextmanager
def replica_read_step(table, side, step, *, rows=None, size=None):
    """Keep the live SQL step and cumulative times inside existing wait reports."""
    op = current_operation()
    if op is None or op.payload["source"] != "replica_snapshot":
        yield
        return
    started = tick_ns()
    label = _table_label(table)
    with _lock:
        op.payload["replica_read"] = dict(table=label, side=side, step=step, rows=rows, bytes=size)
        op.publish_replica_step(started_ns=started, table=label, side=side, step=step)
        totals = op.payload.setdefault("replica_tables", {}).setdefault(_table_key(table), {})
        if size is not None:
            totals[side + "_estimated_bytes"] = size
        if rows is not None:
            totals[side + "_rows"] = rows
    try:
        yield
    except BaseException:
        with _lock:
            op.payload["replica_failed_step"] = op.payload["replica_read"]
        raise
    else:
        with _lock:
            op.payload["replica_last_completed"] = op.payload["replica_read"]
    finally:
        elapsed = (tick_ns() - started) / 1e6
        with _lock:
            op.payload.pop("replica_read", None)
            op.publish_replica_step()
            stage = f"{side}_{step}_ms"
            totals[stage] = round(totals.get(stage, 0) + elapsed, 3)
            key = f"replica_{side}_read_ms" if step != "apply" else "replica_apply_ms"
            op.payload[key] = round(op.payload.get(key, 0) + elapsed, 3)
            if elapsed > op.payload.get("replica_slowest_ms", 0):
                op.payload.update(replica_slowest_ms=round(elapsed, 3), replica_slowest_table=label,
                                  replica_slowest_step=step, replica_slowest_side=side)


def _attach_read_candidates(payload, operation, now, reason):
    """Local intervals only; neither a lease nor a read proves a SQLite owner."""
    try:
        candidates = []
        seen = set()
        for candidate in sorted(_active.values(), key=lambda item: item.started):
            row = candidate.payload
            if (row.get('database_resource') != operation.payload.get('database_resource')
                    or not row.get('connection_id')
                    or row.get('connection_id') == operation.payload.get('connection_id')):
                continue
            if not ((row['source'] in ('_fetch_one_central', '_fetch_all_central')
                     and row['stage'] == 'central_read_execute')
                    or (row['source'] == 'central_read_snapshot_scope'
                        and row['stage'] == 'read_snapshot_active')):
                continue
            key = (row['thread_id'], row['connection_id'])
            if key in seen:
                continue
            seen.add(key)
            if len(candidates) < MAX_READ_CANDIDATES:
                fields = ('operation_id', 'parent_id', 'thread_id', 'connection_id',
                          'source', 'stage', 'started_at')
                candidates.append({**{key: row[key] for key in fields if key in row},
                                   'elapsed_ms': round(max(0.0, now - candidate.started) * 1000),
                                   'stage_elapsed_ms': round(max(0.0, now - candidate.stage_started) * 1000)})
        payload.update(local_read_candidates=candidates,
                       read_candidates_truncated=len(seen) > MAX_READ_CANDIDATES,
                       read_candidate_snapshot_reason=reason,
                       holder_kind='sqlite_native', holder_confidence='unknown')
    except Exception:
        pass  # Observation cannot replace a COMMIT error or prevent rollback.


def _operation_snapshot(op, now, *, include_connections=True):
    result = dict(op.payload, stage_history=list(op.payload['stage_history']),
                  elapsed_ms=round((now-op.started)*1000),
                  stage_elapsed_ms=round((now-op.stage_started)*1000))
    if "replica_tables" in result:
        result["replica_tables"] = {k: dict(v) for k, v in result["replica_tables"].items()}
    token = connection_lifetimes.connection_token_by_id(op._connection_key)
    if token is not None:
        result['connection_token'] = token
    held_stage = {'connection_guard_wait': 'connection_guard_held',
                  'central_io_wait': 'central_io_held'}.get(result['stage'])
    if held_stage:
        holders = []
        for candidate in _active.values():
            if (result.get('mutex_id') and candidate.payload.get('mutex_id') == result['mutex_id']
                    and candidate.payload['thread_id'] != result['thread_id']
                    and candidate.payload.get('held_mutex_stage') == held_stage):
                holders.append(dict(candidate.payload, stage_history=list(candidate.payload['stage_history'])))
                if len(holders) == 4:
                    break
        result.update(holder_kind='local_mutex', holder_confidence='observed' if holders else 'unknown',
                      local_holders=holders)
    elif result['stage'] in ('sqlite_begin_wait', 'commit', 'sqlite_commit_wait'):
        result.update(holder_kind='sqlite_native', holder_confidence='unknown')
        if result['stage'] in ('commit', 'sqlite_commit_wait'):
            _attach_read_candidates(result, op, now, 'commit_wait')
    if include_connections:
        _attach_connection_candidates(result)
    return result


def _attach_connection_candidates(payload):
    try:
        snapshot = connection_lifetimes.candidates(
            payload.get('database_resource', ''),
            exclude_connection_token=payload.get('connection_token'),
        )
        if snapshot:
            payload.update(snapshot)
    except Exception:
        pass


def _threshold(op):
    return min(REPLICA_THRESHOLD_SEC, THRESHOLD_SEC * 2) if op.payload["source"] == "replica_snapshot" else THRESHOLD_SEC


def _snapshot():
    global _last_snapshot
    now = time.monotonic()
    with _lock:
        overdue = [op for op in _active.values() if now - op.started >= _threshold(op)
                   and now - op.last_snapshot >= SNAPSHOT_INTERVAL_SEC]
        if not overdue:
            return
        _last_snapshot = now
        for op in overdue:
            op.last_snapshot = now
        operations = [_operation_snapshot(op, now, include_connections=False) for op in list(_active.values())[:MAX_ACTIVE]]
    resources = list(dict.fromkeys(op['database_resource'] for op in operations if op.get('database_resource')))
    connection_snapshots = []
    for resource in resources[:MAX_DATABASE_SNAPSHOTS]:
        payload = {'database_resource': resource}
        _attach_connection_candidates(payload)
        connection_snapshots.append(payload)
    frames = sys._current_frames()
    stacks = {}
    for tid in {op['thread_id'] for op in operations}:
        frame = frames.get(tid)
        entries = []
        while frame is not None and len(entries) < 16:
            entries.append(f'{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}:{frame.f_code.co_name}')
            frame = frame.f_back
        stacks[str(tid)] = entries
    del frames
    _emit('DB_WAIT_SNAPSHOT', dict(**identity(), operations=operations, stacks=stacks,
                                 connection_registry_snapshots=connection_snapshots,
                                 connection_databases_truncated=len(resources) > MAX_DATABASE_SNAPSHOTS))


def _watch():
    global _thread
    while True:
        time.sleep(0.25)
        with _lock:
            if not _active:
                _thread = None
                return
        try:
            _snapshot()
        except Exception:
            pass


@contextmanager
def observe(source, *, resource='', stage='running', connection=None, database='', mutex=None):
    global _thread
    op = Operation(source, resource, stage, connection, database, mutex)
    registered = False
    try:
        with _lock:
            if len(_active) < MAX_ACTIVE:
                parents = [x for x in _active.values() if x.payload['thread_id'] == op.payload['thread_id']]
                op.payload['parent_id'] = parents[-1].id if parents else ''
                _active[op.id] = op
                registered = True
                if _thread is None:
                    _thread = threading.Thread(target=_watch, name='DBWaitDiagnostics', daemon=True)
                    try:
                        _thread.start()
                    except Exception:
                        _thread = None
    except Exception:
        pass
    outcome = 'ok'
    try:
        yield op
    except BaseException as exc:
        outcome = type(exc).__name__
        with _lock:
            for name in ("sqlite_errorcode", "winerror", "errno"):
                code = getattr(exc, name, None)
                if type(code) is int:
                    op.payload[name] = code
        raise
    finally:
        elapsed = time.monotonic() - op.started
        should_emit = elapsed >= _threshold(op) or outcome != 'ok' or op.payload.get("replica_fallback")
        with _lock:
            final_payload = _operation_snapshot(op, time.monotonic()) if should_emit else None
            if registered:
                _active.pop(op.id, None)
        if should_emit:
            _emit('DB_WAIT_FINISHED', dict(final_payload, outcome=outcome))


def observed_scope(stage):
    """Decorate a generator underneath @contextmanager without changing it."""
    def decorate(fn):
        @functools.wraps(fn)
        def wrapped(self, *args, **kwargs):
            with observe(fn.__name__, resource=getattr(self, 'db_path', ''), stage=stage):
                yield from fn(self, *args, **kwargs)
        return wrapped
    return decorate


def observed_call(stage):
    """Observe synchronous calls without logging their arguments or result."""
    def decorate(fn):
        @functools.wraps(fn)
        def wrapped(self, *args, **kwargs):
            resource = getattr(self, 'db_path', '') or getattr(self, 'central_db_path', '')
            with observe(fn.__name__, resource=resource, stage=stage):
                return fn(self, *args, **kwargs)
        return wrapped
    return decorate
