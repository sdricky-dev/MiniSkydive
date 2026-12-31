"""Notification dispatch with dedupe, rate limit, quiet hours and webhook HMAC (PRD-10 FR-B10)."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Callable, Mapping

from .scheduler import in_quiet_hours

_FAILURE_EVENTS = frozenset({"job.failed", "job.expired", "routine.quarantined", "daemon.recovered"})


def _resolve_secret_ref(ref: str) -> str:
    text = str(ref or "").strip()
    if text.startswith("env:"):
        return os.environ.get(text[4:], "")
    if text.startswith("keychain://"):
        return ""  # keychain resolution is environment specific; skip silently
    return ""


class Notifier:
    """Best-effort notification dispatcher (never raises into the worker loop)."""

    def __init__(
        self,
        cfg: Any,
        *,
        log_fn: Callable[..., None] | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.cfg = cfg
        self._log = log_fn or (lambda *_a, **_k: None)
        self._now = now_fn or time.time
        self._sent: set[tuple[str, str]] = set()
        self._window: deque[float] = deque()
        self.sent_count = 0
        self.skipped_count = 0

    def _rate_limited(self, now: float) -> bool:
        while self._window and now - self._window[0] > 300.0:
            self._window.popleft()
        limit = max(1, int(getattr(self.cfg, "max_per_5min", 5) or 5))
        return len(self._window) >= limit

    def notify(
        self,
        event: str,
        *,
        job_id: str = "",
        routine_id: str = "",
        state: str = "",
        reason: str = "",
        extra: Mapping[str, Any] | None = None,
    ) -> bool:
        now = self._now()
        key = (str(event), str(job_id))
        if key in self._sent:
            self.skipped_count += 1
            self._log("notify.skipped", notify_event=event, job_id=job_id, reason="dedupe")
            return False
        quiet = in_quiet_hours(getattr(self.cfg, "quiet_hours", ""), now)
        if quiet and event not in _FAILURE_EVENTS:
            self.skipped_count += 1
            self._log("notify.skipped", notify_event=event, job_id=job_id, reason="quiet_hours")
            return False
        if self._rate_limited(now):
            self.skipped_count += 1
            self._log("notify.skipped", notify_event=event, job_id=job_id, reason="rate_limited")
            return False
        payload: dict[str, Any] = {
            "event": event,
            "job_id": job_id,
            "routine_id": routine_id,
            "state": state,
            "reason": reason,
            "ts": now,
        }
        if extra:
            payload.update({k: v for k, v in extra.items() if k not in ("secret", "token", "params")})
        delivered = False
        if bool(getattr(self.cfg, "system", False)):
            delivered = self._send_system(event, payload) or delivered
        if getattr(self.cfg, "webhook_url", ""):
            delivered = self._send_webhook(payload) or delivered
        if bool(getattr(self.cfg, "im", False)):
            self._log("notify.skipped", notify_event=event, job_id=job_id, reason="im_unavailable")
        self._sent.add(key)
        self._window.append(now)
        self.sent_count += 1
        self._log("notify.sent", notify_event=event, job_id=job_id, routine_id=routine_id, state=state, delivered=delivered)
        return delivered

    def _send_system(self, event: str, payload: Mapping[str, Any]) -> bool:
        if os.environ.get("SKYDIVE_DAEMON_DISABLE_SYSTEM_NOTIFY", "").lower() in ("1", "true", "yes"):
            return False
        title = "MiniSkydive 后台作业"
        body = f"{event} · {payload.get('routine_id') or payload.get('job_id') or ''} · {payload.get('reason') or ''}"
        try:
            if sys.platform == "darwin" and shutil.which("osascript"):
                script = f'display notification {json.dumps(body, ensure_ascii=False)} with title {json.dumps(title, ensure_ascii=False)}'
                subprocess.run(["osascript", "-e", script], timeout=3, check=False, capture_output=True)
                return True
            if sys.platform.startswith("linux") and shutil.which("notify-send"):
                subprocess.run(["notify-send", title, body], timeout=3, check=False, capture_output=True)
                return True
        except Exception:
            return False
        return False

    def _send_webhook(self, payload: Mapping[str, Any]) -> bool:
        url = str(getattr(self.cfg, "webhook_url", "") or "").strip()
        if not url:
            return False
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        secret = _resolve_secret_ref(str(getattr(self.cfg, "webhook_secret_ref", "") or ""))
        if secret:
            digest = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
            headers["X-Skydive-Signature"] = f"sha256={digest}"
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 - configured local/trusted webhook
                    if 200 <= int(getattr(resp, "status", 200)) < 300:
                        return True
            except Exception:
                if attempt < 2:
                    time.sleep(0.2)
        self._log("notify.failed", notify_event=payload.get("event"), job_id=payload.get("job_id"), reason="webhook_failed")
        return False
