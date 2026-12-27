"""Timing outside transaction boundaries. Never serialize a command or its arguments."""
from __future__ import annotations

from contextlib import suppress
from hashlib import blake2b
import os
from time import perf_counter

from rem_card.app.write_operation_diagnostics import safe_write_metric, write_diagnostic_fields, write_operation_family


# Link views of one administration only within this process. Never persist the key.
_MARK_KEY = os.urandom(16)


def requested(action, started):
    with suppress(Exception):
        action.diagnostic_requested_at = started


def mark_snapshot(widget, source, generation, cursor, *, requested_at=None):
    """Keep display time separate from the age of the originating request."""
    with suppress(Exception):
        widget._mark_snapshot = (source, generation, cursor, perf_counter(), requested_at)


def mark_requested(action, widget, source, displayed_version):
    """Freeze view provenance at click time, outside the journalled payload."""
    with suppress(Exception):
        fields = {"mark_source": source, "displayed_version": displayed_version}
        snapshot = getattr(widget, "_mark_snapshot", None)
        if snapshot:
            origin, generation, cursor, applied, started = snapshot
            fields.update(snapshot_source=origin, snapshot_generation=generation,
                          snapshot_change_id=cursor, display_age_ms=round((perf_counter() - applied) * 1000, 3))
            if type(started) in (float, int) and 0 < started <= applied:
                fields["request_age_ms"] = round((perf_counter() - started) * 1000, 3)
        action.mark_diagnostics = fields


def mark_outcome_fields(action, error=None, result=None):
    """Whitelist scalar fields. Neither the command nor the receipt is logged."""
    if action is None or not hasattr(action, "mark_diagnostics"):
        return {}
    fields = {}
    with suppress(Exception):
        context = action.mark_diagnostics
        if action.args and type(action.args[0]) is int:
            fields["mark_ref"] = blake2b(str(action.args[0]).encode("ascii"), key=_MARK_KEY, digest_size=12).hexdigest()
        for key in ("mark_source", "snapshot_source"):
            if context.get(key) in {"doctor_table", "nurse_table", "panel", "w1a", "cache", "snapshot"}:
                fields[key] = context[key]
        for key in ("displayed_version", "snapshot_generation", "snapshot_change_id", "display_age_ms", "request_age_ms"):
            if type(context.get(key)) in (int, float):
                fields[key] = context[key]
        if type(version := action.kwargs.get("expected_version")) is int:
            fields["expected_version"] = version
        if error is not None:
            reason = getattr(error, "reason", None)
            if reason in {"displayed_version_changed", "version_update_mismatch", "version_cancel_mismatch"}:
                fields["conflict_reason"] = reason
            if type(actual := getattr(error, "current_version", None)) is int:
                fields["actual_version"] = actual
        elif isinstance(result, dict) and isinstance(result.get("after"), dict):
            if type(actual := result["after"].get("version")) is int:
                fields["committed_version"] = actual
    return fields


class ClinicalTiming:
    def __init__(self, action, metadata, submitted, queue):
        self.started = submitted
        with suppress(Exception):
            requested_at = getattr(action, "diagnostic_requested_at", None)
            if isinstance(requested_at, (int, float)) and 0 < requested_at <= submitted:
                self.started = requested_at
                # A resubmission must not charge the user's time between attempts.
                action.diagnostic_requested_at = None
        self.fields = {}
        with suppress(Exception):
            self.fields.update(write_diagnostic_fields(metadata), method=write_operation_family(action.method),
                               submit_ms=round((submitted - self.started) * 1000, 3))
            self.fields["queue_depth"] = queue.pending_count()
            self.fields["queue_active"] = queue.active_count()
        with suppress(Exception):
            for key in ("orders", "deleted_order_ids", "dirty_admin_keys"):
                if key in action.kwargs:
                    self.fields[key + "_count"] = len(action.kwargs[key])
            if action.method in ("set_nurse_order_mark", "cancel_nurse_order_mark",
                                 "set_doctor_order_mark", "cancel_doctor_order_mark"):
                self.fields["marks_count"] = 1

    def stamp(self, key):
        with suppress(Exception):
            self.fields[key] = round((perf_counter() - self.started) * 1000, 3)

    def prepare(self, function, action, description):
        self.stamp("journal_start_ms")
        try:
            return function(action, description)
        finally:
            self.stamp("journal_end_ms")

    def finish(self, state, *, callback=False):
        self.stamp("ui_end_ms" if callback else "settled_ms")
        with suppress(Exception):
            elapsed = self.fields["ui_end_ms" if callback else "settled_ms"]
            if elapsed >= 500 or state != "committed":
                safe_write_metric("clinical_write_timeline", elapsed, result=state,
                                  phase="ui" if callback else "settled", **self.fields)

    def callback(self, function, state):
        if not function:
            return function

        def timed(*args, **kwargs):
            self.stamp("ui_start_ms")
            try:
                result = function(*args, **kwargs)
            except BaseException:
                self.finish("callback_failed", callback=True)
                raise
            self.finish(state, callback=True)
            return result
        return timed
