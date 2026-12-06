import ctypes
import json
import os
import socket
import sys
import time
from datetime import datetime
from typing import Any, Optional

from rem_card.app.process_launch import popen_hidden
from rem_card.app.runtime_paths import get_executable_dir, is_compiled, resolve_baza_dir
from rem_card.app.update_checker import (
    TERMINAL_UPDATE_LOCK_STATES,
    UpdateCandidate,
    get_update_lock_path,
    get_update_starting_lock_path,
    update_lock_payload_matches_target,
    update_lock_scope_id,
)


UPDATE_LOCK_STALE_SEC = 30 * 60
UPDATE_STARTING_LOCK_STALE_SEC = 5 * 60
LEGACY_STARTING_LOCK_STALE_SEC = 15
UPDATER_EXE_NAME = "RemCardUpdater.exe"
UNIFIED_APP_EXE_NAME = "RemCard.exe"
LOCAL_UPDATE_STARTING_LOCK_NAME = ".remcard_update_starting.lock"
UPDATER_WINDOW_WAIT_MS = 15_000


def _read_lock_payload(lock_path: str) -> Optional[dict[str, Any]]:
    try:
        with open(lock_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        return payload if isinstance(payload, dict) else None
    except FileNotFoundError:
        return None
    except Exception:
        return {"timestamp": _safe_mtime(lock_path), "unreadable": True}


def _safe_mtime(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except Exception:
        return 0.0


def _payload_age(payload: Optional[dict[str, Any]], lock_path: str) -> float:
    if payload and isinstance(payload.get("timestamp"), (int, float)):
        return max(0.0, time.time() - float(payload["timestamp"]))
    mtime = _safe_mtime(lock_path)
    return max(0.0, time.time() - mtime) if mtime else UPDATE_LOCK_STALE_SEC + 1


def _is_pid_alive(pid: Any) -> bool:
    try:
        value = int(pid or 0)
    except Exception:
        return False
    if value <= 0:
        return False
    if value == os.getpid():
        return True
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, value)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True
            return int(exit_code.value) == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(value, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _starting_lock_is_dead(payload: dict[str, Any], lock_path: str) -> bool:
    if str(payload.get("state") or "") != "starting":
        return False

    updater_pid = payload.get("updater_pid")
    if updater_pid:
        return not _is_pid_alive(updater_pid)

    legacy_pid = payload.get("pid")
    if legacy_pid and not _is_pid_alive(legacy_pid):
        return True

    return _payload_age(payload, lock_path) > LEGACY_STARTING_LOCK_STALE_SEC


def _active_update_lock_owner_is_dead(payload: dict[str, Any]) -> bool:
    if str(payload.get("state") or "").strip().lower() != "active":
        return False
    payload_host = str(payload.get("host") or "").strip().lower().split(".", 1)[0]
    current_host = str(socket.gethostname() or "").strip().lower().split(".", 1)[0]
    if not payload_host or not current_host or payload_host != current_host:
        return False
    try:
        pid = int(payload.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    return pid > 0 and not _is_pid_alive(pid)


def _active_lock_payload(path: str, stale_sec: int, *, target_dir: Optional[str] = None) -> Optional[dict[str, Any]]:
    payload = _read_lock_payload(path)
    if not payload:
        return None

    if str(payload.get("state") or "").strip().lower() in TERMINAL_UPDATE_LOCK_STATES:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except Exception:
            # A terminal lock is logically inactive even when a brief SMB/ACL
            # problem prevents immediate physical cleanup.
            pass
        return None

    if target_dir and not update_lock_payload_matches_target(payload, target_dir):
        return None

    if _active_update_lock_owner_is_dead(payload):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except Exception:
            # The owning updater is confirmed dead on this host, so a stale
            # SMB file must not block the newly installed application.
            pass
        return None

    if _starting_lock_is_dead(payload, path):
        try:
            os.remove(path)
        except Exception:
            return payload
        return None

    if _payload_age(payload, path) > stale_sec:
        try:
            os.remove(path)
        except Exception:
            return payload
        return None

    return payload


def _is_lock_active(path: str, stale_sec: int, *, target_dir: Optional[str] = None) -> bool:
    return _active_lock_payload(path, stale_sec, target_dir=target_dir) is not None


def _default_lock_paths(target_dir: str) -> list[tuple[str, int]]:
    paths = [(get_local_update_starting_lock_path(target_dir), UPDATE_STARTING_LOCK_STALE_SEC)]
    try:
        paths.extend(
            [
                (get_update_lock_path(target_dir=target_dir), UPDATE_LOCK_STALE_SEC),
                (get_update_starting_lock_path(target_dir=target_dir), UPDATE_STARTING_LOCK_STALE_SEC),
                (get_update_lock_path(), UPDATE_LOCK_STALE_SEC),
                (get_update_starting_lock_path(), UPDATE_STARTING_LOCK_STALE_SEC),
            ]
        )
    except Exception:
        # The host-local lock remains authoritative for launches targeting this
        # installation even during a transient SMB failure.
        pass
    result: list[tuple[str, int]] = []
    seen: set[str] = set()
    for path, stale_sec in paths:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        result.append((path, stale_sec))
    return result


def get_active_update_lock_payload(
    lock_path: Optional[str] = None,
    *,
    target_dir: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    if not is_compiled():
        return None

    try:
        target = os.path.abspath(target_dir or get_executable_dir())
        if lock_path:
            return _active_lock_payload(lock_path, UPDATE_LOCK_STALE_SEC, target_dir=target)
        for path, stale_sec in _default_lock_paths(target):
            payload = _active_lock_payload(path, stale_sec, target_dir=target)
            if payload:
                return payload
    except Exception:
        return None
    return None


def is_update_in_progress(lock_path: Optional[str] = None, *, target_dir: Optional[str] = None) -> bool:
    return get_active_update_lock_payload(lock_path, target_dir=target_dir) is not None


def describe_update_lock(lock_path: Optional[str] = None, *, target_dir: Optional[str] = None) -> str:
    try:
        payload = get_active_update_lock_payload(lock_path, target_dir=target_dir) or {}
    except Exception:
        return "Обновление программы уже выполняется."
    host = payload.get("host") or "неизвестно"
    started_at = payload.get("started_at") or ""
    version = payload.get("target_version") or ""
    details = []
    if version:
        details.append(f"версия {version}")
    details.append(f"компьютер: {host}")
    if started_at:
        details.append(f"начато: {started_at}")
    return "Обновление программы уже выполняется.\n\n" + "\n".join(details)


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_local_update_starting_lock_path(target_dir: str) -> str:
    return os.path.join(os.path.abspath(target_dir), LOCAL_UPDATE_STARTING_LOCK_NAME)


def _write_starting_lock(path: str, candidate: UpdateCandidate, target_dir: str) -> bool:
    payload = {
        "timestamp": time.time(),
        "started_at": _now_text(),
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "updater_pid": 0,
        "state": "starting",
        "source": candidate.prog_dir,
        "target": target_dir,
        "target_scope": update_lock_scope_id(target_dir),
        "target_version": candidate.version,
    }
    raw = json.dumps(payload, ensure_ascii=True, indent=2).encode("utf-8")
    # The usual case needs only the atomic creation. In particular, do not
    # mkdir/stat/read a missing network lock before every successful launch.
    # Existing locks still go through the same stale/owner checks.
    for attempt in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, raw)
            finally:
                os.close(fd)
            return True
        except FileNotFoundError:
            if attempt:
                return False
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
            except Exception:
                return False
        except FileExistsError:
            if attempt or _is_lock_active(path, UPDATE_STARTING_LOCK_STALE_SEC, target_dir=target_dir):
                return False
        except Exception:
            return False
    return False


def _mark_starting_lock_updater_pid(path: str, pid: Any) -> None:
    try:
        # A fast updater may already have consumed this lock. Opening r+
        # avoids recreating it after the updater has removed it.
        with open(path, "r+", encoding="utf-8") as fh:
            payload = json.load(fh)
            if not isinstance(payload, dict):
                return
            payload["updater_pid"] = int(pid or 0)
            payload["state"] = "starting"
            payload["timestamp"] = time.time()
            fh.seek(0)
            json.dump(payload, fh, ensure_ascii=True, indent=2)
            fh.truncate()
    except Exception:
        pass


def _remove_lock_quietly(path: str):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except Exception:
        pass


def _wait_for_updater_window(process: Any) -> None:
    """Best-effort GUI handoff, including updaters from older full packages.

    This runs on the caller's launch worker. A timeout is not a failed update:
    Windows/SMB may still be loading the executable and its Qt runtime.
    """
    if os.name != "nt":
        return
    handle = getattr(process, "_handle", None)
    if not handle:
        return
    try:
        wait_for_input_idle = ctypes.windll.user32.WaitForInputIdle
        wait_for_input_idle.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        wait_for_input_idle.restype = ctypes.c_ulong
        wait_for_input_idle(int(handle), UPDATER_WINDOW_WAIT_MS)
    except Exception:
        # Non-GUI processes and platforms without this API still retain the
        # normal launch/early-exit checks below.
        pass


def launch_update(
    candidate: UpdateCandidate,
    *,
    restart_exe: Optional[str] = None,
    wait_for_parent: bool = True,
    wait_for_window: bool = False,
    breakaway: bool = False,
) -> bool:
    if not is_compiled():
        return False
    try:
        baza_dir = resolve_baza_dir()
        target_dir = get_executable_dir()
        lock_path = get_update_lock_path(baza_dir, target_dir=target_dir)
        starting_lock_path = get_update_starting_lock_path(baza_dir, target_dir=target_dir)
        local_starting_lock_path = get_local_update_starting_lock_path(target_dir)
    except Exception:
        return False

    updater_path = os.path.join(candidate.prog_dir, UPDATER_EXE_NAME)
    if not updater_path or not os.path.isfile(updater_path):
        return False

    if is_update_in_progress(target_dir=target_dir):
        return False
    if not _write_starting_lock(local_starting_lock_path, candidate, target_dir):
        return False
    if not _write_starting_lock(starting_lock_path, candidate, target_dir):
        _remove_lock_quietly(local_starting_lock_path)
        return False

    args = [
        updater_path,
        "--source",
        candidate.prog_dir,
        "--target",
        target_dir,
        "--baza-dir",
        baza_dir,
        "--lock",
        lock_path,
        "--starting-lock",
        starting_lock_path,
        "--local-starting-lock",
        local_starting_lock_path,
        "--parent-pid",
        str(os.getpid() if wait_for_parent else 0),
        "--target-version",
        candidate.version,
        "--launcher-host",
        socket.gethostname(),
    ]
    if restart_exe:
        args.extend(["--restart-exe", restart_exe])

    try:
        launch_options = {"breakaway": True} if breakaway else {}
        process = popen_hidden(args, cwd=os.path.dirname(os.path.abspath(updater_path)), **launch_options)
        _mark_starting_lock_updater_pid(starting_lock_path, getattr(process, "pid", 0))
        _mark_starting_lock_updater_pid(local_starting_lock_path, getattr(process, "pid", 0))
        poll = getattr(process, "poll", None)
        if callable(poll):
            time.sleep(0.2)
            if poll() is not None:
                _remove_lock_quietly(starting_lock_path)
                _remove_lock_quietly(local_starting_lock_path)
                return False
        if wait_for_window:
            _wait_for_updater_window(process)
            if callable(poll) and poll() is not None:
                _remove_lock_quietly(starting_lock_path)
                _remove_lock_quietly(local_starting_lock_path)
                return False
        return True
    except Exception:
        _remove_lock_quietly(starting_lock_path)
        _remove_lock_quietly(local_starting_lock_path)
        return False


def launch_unified_update(
    candidate: UpdateCandidate,
    *,
    wait_for_parent: bool = True,
    wait_for_window: bool = False,
    breakaway: bool = False,
) -> bool:
    """Launch an update and return to the single RemCard entry afterwards."""
    launch_options = {"wait_for_window": True} if wait_for_window else {}
    if breakaway:
        launch_options["breakaway"] = True
    return launch_update(
        candidate,
        restart_exe=UNIFIED_APP_EXE_NAME,
        wait_for_parent=wait_for_parent,
        **launch_options,
    )


def current_exe_name() -> str:
    return os.path.basename(sys.executable or "")
