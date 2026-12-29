"""Avoid repeated monitor enumeration for Windows group policy broadcasts."""

import ctypes
import sys
from ctypes import wintypes

from PySide6.QtCore import QAbstractNativeEventFilter


def _is_policy_change(msg):
    if msg.message != 0x001A or msg.wParam not in (0, 1) or not msg.lParam:
        return False
    # WM_SETTINGCHANGE strings belong to the sender. Read only the exact
    # documented "Policy" marker including its terminator, never retain it.
    if sys.platform != "win32":
        return False
    marker = ctypes.create_unicode_buffer(7)
    # A malformed message must not crash the GUI. Ask Windows to copy from
    # our own address space only when the entire marker is readable.
    readable = ctypes.windll.kernel32.ReadProcessMemory(
        ctypes.c_void_p(-1), ctypes.c_void_p(msg.lParam), marker, ctypes.sizeof(marker), None,
    )
    return bool(readable) and marker[:] == "Policy\0"


class _PolicyFilter(QAbstractNativeEventFilter):
    def nativeEventFilter(self, event_type, message):
        if event_type == b"windows_generic_MSG" and _is_policy_change(wintypes.MSG.from_address(int(message))):
            return True, 0
        return False, 0


def install_policy_filter(app):
    # On Windows 10, Qt 6.12 re-reads monitor profiles for every HWND on
    # policy refresh. mscms leaks registry handles even for unchanged screens.
    # Actual display, DPI, theme and work-area changes must still reach Qt.
    if sys.platform != "win32" or app.platformName() != "windows":
        return
    if getattr(app, "_remcard_policy_filter", None) is None:
        app._remcard_policy_filter = _PolicyFilter()
        app.installNativeEventFilter(app._remcard_policy_filter)
