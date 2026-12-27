"""Best-effort frontmost application detection (spec §6.1 weak scope hint).

The runtime passes the host's frontmost application name to
:func:`context.experience_store.ExperienceStore.retrieve` so that cards scoped to the
app the user is looking at still match with a weak scope score (0.7) even when the
goal text itself does not mention the app.

Design constraints:

* never raises and never blocks for long — returns ``None`` when there is no GUI
  session, no permission, or the platform is unsupported (Linux / Android);
* only the **host** platform is queried: a remote target (e.g. ``windows`` configured
  on a macOS host) returns ``None`` instead of leaking the local app name.

Implementations:

* macOS — ``Quartz.CGWindowListCopyWindowInfo``: the first on-screen, layer-0 window's
  ``kCGWindowOwnerName`` (no screen-recording / accessibility permission required);
* Windows — ``GetForegroundWindow`` → ``GetWindowThreadProcessId`` → process image
  basename (``notepad.exe`` → ``Notepad``-style name is returned as ``notepad``);
* everywhere else — ``None``.
"""
from __future__ import annotations

from typing import Any, Iterable


def _host_target() -> str:
    """Canonical backend for the host platform (``macos`` / ``windows`` / ``linux``)."""
    from ..actions.executor import normalize_device_target

    return normalize_device_target("auto")


def _frontmost_owner(windows: Iterable[dict[str, Any]]) -> str | None:
    """Return the owner name of the first on-screen layer-0 window (macOS Quartz rows)."""
    for window in windows or ():
        try:
            layer = int(window.get("kCGWindowLayer", 0))
        except (TypeError, ValueError):
            continue
        if layer != 0:
            continue
        owner = window.get("kCGWindowOwnerName")
        if isinstance(owner, str) and owner.strip():
            return owner.strip()
    return None


def _macos_frontmost_app() -> str | None:
    try:
        import Quartz  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        options = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
        windows = Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID) or []
        return _frontmost_owner(windows)
    except Exception:
        return None


def _windows_frontmost_app() -> str | None:
    try:
        import ctypes
    except Exception:
        return None
    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not handle:
            return None
        try:
            size = ctypes.c_ulong(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return None
            base = buf.value.replace("/", "\\").rsplit("\\", 1)[-1]
            if base.lower().endswith(".exe"):
                base = base[:-4]
            return base.strip() or None
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


def _platform_frontmost_app(platform: str) -> str | None:
    if platform == "macos":
        return _macos_frontmost_app()
    if platform == "windows":
        return _windows_frontmost_app()
    return None


def detect_frontmost_app(target: str | None = None) -> str | None:
    """Return the host's frontmost application name, or ``None``.

    ``target`` is the runtime's resolved device target; when it differs from the host
    platform the host's frontmost app is irrelevant and ``None`` is returned.  Never
    raises: any failure degrades to ``None`` so the first-step injection still works.
    """
    try:
        from ..actions.executor import normalize_device_target

        host = normalize_device_target("auto")
        resolved = normalize_device_target(target or "auto")
        if resolved != host:
            return None
        name = _platform_frontmost_app(host)
        return name.strip() if isinstance(name, str) and name.strip() else None
    except Exception:
        return None
