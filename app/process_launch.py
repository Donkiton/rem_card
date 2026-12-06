from __future__ import annotations

import os
import subprocess
from typing import Any, Sequence


_CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def hidden_window_creationflags(*, detached: bool = False) -> int:
    if os.name != "nt":
        return 0
    flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0) or 0)
    if detached:
        flags |= int(getattr(subprocess, "DETACHED_PROCESS", 0) or 0)
    return flags


def hidden_window_startupinfo():
    if os.name != "nt":
        return None
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    if startupinfo_cls is None:
        return None
    startupinfo = startupinfo_cls()
    startupinfo.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0) or 0)
    startupinfo.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0) or 0)
    return startupinfo


def popen_hidden(args: Sequence[str], *, breakaway: bool = False, **kwargs: Any):
    if os.name == "nt":
        flags = kwargs.get("creationflags", hidden_window_creationflags())
        if breakaway:
            flags |= _CREATE_BREAKAWAY_FROM_JOB
        kwargs["creationflags"] = flags
        startupinfo = hidden_window_startupinfo()
        if startupinfo is not None:
            kwargs.setdefault("startupinfo", startupinfo)
    return subprocess.Popen(args, **kwargs)
