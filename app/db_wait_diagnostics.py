"""Bounded observation only: no SQL, lock takeover, retries or UI notifications."""
from __future__ import annotations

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

THRESHOLD_SEC = 5.0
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
_lock = threading.RLock()
_active = {}
_thread = None
_last_snapshot = float('-inf')
_SESSION_ID = uuid.uuid4().hex


def identity():
    return dict(pid=os.getpid(), host=socket.gethostname(),
                role=_source(os.environ.get('REMCARD_UI_ROLE')), session_id=_SESSION_ID)


def _resource(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:16] if value else ''


def _emit(event, payload):
    try:
        import json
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
        self.stage_started = self.started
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
            history.append(dict(stage=self.payload['stage'],
                                elapsed_ms=round((now-self.stage_started)*1000)))
            del history[:-16]
            self.payload['stage'] = value
            if value in ('connection_guard_held', 'central_io_held') and 'mutex_id' in self.payload:
                self.payload['held_mutex_stage'] = value
            self.stage_started = now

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


def current_operation():
    with _lock:
        current = [op for op in _active.values() if op.payload['thread_id'] == threading.get_ident()]
        return current[-1] if current else None


@contextmanager
def replica_read_step(table, side, step, *, rows=None, size=None):
    """Keep the live SQL step and cumulative times inside existing wait reports."""
    op = current_operation()
    if op is None or op.payload["source"] != "replica_snapshot":
        yield
        return
    started = time.perf_counter()
    label = table if table in _REPLICA_TABLES else "other"
    with _lock:
        op.payload["replica_read"] = dict(table=label, side=side, step=step, rows=rows, bytes=size)
    try:
        yield
    finally:
        elapsed = (time.perf_counter() - started) * 1000
        with _lock:
            op.payload.pop("replica_read", None)
            key = f"replica_{side}_read_ms"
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


def _snapshot():
    global _last_snapshot
    now = time.monotonic()
    with _lock:
        if now - _last_snapshot < SNAPSHOT_INTERVAL_SEC:
            return
        overdue = [op for op in _active.values() if now - op.started >= THRESHOLD_SEC]
        if not overdue:
            return
        _last_snapshot = now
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
        time.sleep(1)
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
        raise
    finally:
        elapsed = time.monotonic() - op.started
        should_emit = elapsed >= THRESHOLD_SEC or outcome != 'ok'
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
