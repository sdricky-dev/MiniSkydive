"""Background daemon (PRD-10): job queue, scheduler, locks, notifications and control API."""
from __future__ import annotations

from .errors import DaemonError
from .service import Daemon

__all__ = ["Daemon", "DaemonError"]
