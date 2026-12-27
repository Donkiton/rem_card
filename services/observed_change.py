"""Use only confirmed, recent monitor observations for synchronous cache checks."""

import logging
import os
import time


READ_MONITOR_STATE_MAX_AGE_SEC = max(
    2.0, float(os.environ.get("REMCARD_READ_MONITOR_STATE_MAX_AGE_SEC", "5")),
)


def confirmed_monitor_state(service) -> tuple[int, int] | None:
    """Return (epoch, cursor) without probing the database on the UI thread."""
    getter = getattr(service, "get_observed_change_state", None)
    if not callable(getter):
        getter = getattr(getattr(service, "data_service", None), "get_observed_change_state", None)
    if not callable(getter):
        return None
    try:
        state = getter()
        if not state:
            return None
        # A BUSY/deferred poll can publish a fallback cursor with a zero timestamp.
        observed = float(state["observed_monotonic"])
        if observed <= 0 or not 0 <= time.monotonic() - observed <= READ_MONITOR_STATE_MAX_AGE_SEC:
            return None
        if int(state["refresh_request_seq"]) != int(state["refresh_observed_seq"]):
            return None
        return int(state["state_epoch"]), int(state["change_id"])
    except Exception as exc:
        logging.getLogger(__name__).debug("Monitor observation unavailable: %s", exc)
        return None


def snapshot_is_current(service, version) -> bool:
    state = confirmed_monitor_state(service)
    if state is None or version is None:
        return False
    try:
        # A lower cursor can indicate a restored database. Revalidate in the background.
        return 0 <= state[1] == int(version)
    except (TypeError, ValueError, OverflowError):
        return False
