"""Timing outside transaction boundaries. Never serialize a command or its arguments."""
from __future__ import annotations

from contextlib import suppress
from time import perf_counter

from rem_card.app.write_operation_diagnostics import safe_write_metric, write_diagnostic_fields, write_operation_family


def requested(action, started):
    with suppress(Exception):
        action.diagnostic_requested_at = started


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
