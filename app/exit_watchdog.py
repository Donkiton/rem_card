"""Publish the shutdown deadline and record a slow exit without terminating it."""

from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


_DIAGNOSTIC_WAIT_SEC = 0.1
_PUBLISH_RETRY_SEC = 0.2


def record_exit_stage(stage, **fields):
    """Sparse process samples, including Qt notifications that may precede a cancelled exit."""
    try:
        from rem_card.app.incident_diagnostics import process_sample
        from rem_card.app.local_metrics import record_metric
        record_metric("application_exit_stage", 1, stage=stage, **process_sample(), **fields)
    except Exception:
        pass


def record_session_end_request(_manager):
    # Observational only. Qt retains control of session management and cancellation.
    record_exit_stage("windows_session_end_requested")


def record_quit_signal():
    record_exit_stage("about_to_quit")


@dataclass(slots=True)
class _ArmSession:
    generation: int
    stage: str
    started_monotonic: float
    deadline_monotonic: float
    wake: threading.Event = field(default_factory=threading.Event)
    marker_pending: bool = False


class ExitWatchdog:
    """Keep a diagnostic deadline independent of the Qt event loop."""

    def __init__(
        self,
        timeout_sec: float = 30.0,
        diagnostic_dir: str | os.PathLike[str] | None = None,
        instance=None,
    ) -> None:
        timeout = float(timeout_sec)
        if not math.isfinite(timeout) or timeout < 0.0:
            raise ValueError("timeout_sec must be a finite non-negative number")

        self.timeout_sec = timeout
        self.diagnostic_dir = Path(diagnostic_dir) if diagnostic_dir is not None else None
        self._instance = instance
        self._lock = threading.Lock()
        self._session: _ArmSession | None = None
        self._generation = 0

    @property
    def armed(self) -> bool:
        with self._lock:
            return self._session is not None

    @property
    def handoff_breakaway(self) -> bool:
        return bool(getattr(self._instance, "job", None))

    def arm(self, stage: str = "shutdown") -> None:
        """Start one deadline; repeated calls leave the original deadline intact."""
        with self._lock:
            if self._session is not None:
                return
            now = time.monotonic()
            self._generation += 1
            session = _ArmSession(
                generation=self._generation,
                stage=str(stage),
                started_monotonic=now,
                deadline_monotonic=now + self.timeout_sec,
            )
            self._session = session
            if self._instance is not None:
                session.marker_pending = self._instance.publish(now) is False

        thread = threading.Thread(
            target=self._watch,
            args=(session,),
            name=f"RemCardExitWatchdog-{session.generation}",
            daemon=True,
        )
        try:
            thread.start()
        except BaseException:
            with self._lock:
                if self._session is session:
                    self._session = None
                    if self._instance is not None:
                        self._instance.cancel()
            raise

    def set_stage(self, stage: str) -> None:
        with self._lock:
            if self._session is not None:
                self._session.stage = str(stage)

    def disarm(self) -> None:
        """Cancel the current generation without waiting for its daemon thread."""
        with self._lock:
            session = self._session
            self._session = None
            if session is not None and self._instance is not None:
                self._instance.cancel()
        if session is not None:
            session.wake.set()

    def _watch(self, session: _ArmSession) -> None:
        reported_delay = False
        while True:
            remaining = session.deadline_monotonic - time.monotonic()
            if not reported_delay and remaining <= 0:
                self._record_delay(session)
                reported_delay = True
            if not session.marker_pending and reported_delay:
                return
            delay = _PUBLISH_RETRY_SEC if session.marker_pending else remaining
            if not reported_delay:
                delay = min(delay, max(0.0, remaining))
            if session.wake.wait(delay):
                return
            if session.marker_pending:
                with self._lock:
                    if self._session is not session:
                        return
                    session.marker_pending = self._instance.publish(session.started_monotonic) is False

    def _record_delay(self, session: _ArmSession) -> None:
        with self._lock:
            if self._session is not session:
                return
            stage = session.stage

        triggered = time.monotonic()
        payload = {
            "reason": "slow_shutdown",
            "pid": os.getpid(),
            "stage": stage,
            "timing": {
                "timeout_sec": self.timeout_sec,
                "armed_monotonic": session.started_monotonic,
                "deadline_monotonic": session.deadline_monotonic,
                "triggered_monotonic": triggered,
                "elapsed_sec": max(0.0, triggered - session.started_monotonic),
                "triggered_unix": time.time(),
            },
        }
        self._save_diagnostic_bounded(payload)

    def _save_diagnostic_bounded(self, payload: dict[str, Any]) -> None:
        if self.diagnostic_dir is None:
            return

        finished = threading.Event()

        def save() -> None:
            try:
                self._write_diagnostic(payload)
            except BaseException:
                pass
            finally:
                finished.set()

        writer = threading.Thread(
            target=save,
            name="RemCardExitWatchdogDiagnostic",
            daemon=True,
        )
        try:
            writer.start()
        except BaseException:
            return
        finished.wait(_DIAGNOSTIC_WAIT_SEC)

    def _write_diagnostic(self, payload: dict[str, Any]) -> None:
        diagnostic_dir = self.diagnostic_dir
        if diagnostic_dir is None:
            return
        diagnostic_dir.mkdir(parents=True, exist_ok=True)
        path = diagnostic_dir / (
            f"exit_watchdog_{payload['pid']}_{time.time_ns()}.json"
        )
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
