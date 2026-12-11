"""Audit trail: one JSON line per mail operation on the `mailgrant.audit` logger.

Kept to metadata — agent, action, mailbox, UID, recipients, outcome. Message
bodies and subjects never go here: the log usually ends up somewhere with
looser access than the mailboxes themselves.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

log = logging.getLogger("mailgrant.audit")

_enabled = True
# Extra destinations for each entry, e.g. the web app's history table. A
# failing sink is logged and skipped: auditing must never break a mail call.
_sinks: list[Callable[[dict[str, Any]], None]] = []


# Who called last, for "last used" in the web app. Every authenticated call
# counts, even ones that leave no audit line (whoami, tools/list, a status
# check), but each agent is written at most once a minute.
_seen_listeners: list[Callable[[str, str, str], None]] = []
_seen_at: dict[str, float] = {}
_seen_lock = threading.Lock()
SEEN_EVERY = 60.0


def configure(enabled: bool) -> None:
    global _enabled
    _enabled = enabled


def add_sink(sink: Callable[[dict[str, Any]], None]) -> None:
    if sink not in _sinks:
        _sinks.append(sink)


def clear_sinks() -> None:
    _sinks.clear()
    _seen_listeners.clear()
    _seen_at.clear()


def add_seen_listener(listener: Callable[[str, str, str], None]) -> None:
    if listener not in _seen_listeners:
        _seen_listeners.append(listener)


def seen(agent: str, via: str) -> None:
    """Note that `agent` just made an authenticated call over `via` (rest or mcp)."""
    if not _seen_listeners:
        return
    now = time.monotonic()
    with _seen_lock:
        if now - _seen_at.get(agent, -SEEN_EVERY) < SEEN_EVERY:
            return
        _seen_at[agent] = now
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for listener in list(_seen_listeners):
        try:
            listener(agent, via, ts)
        except Exception:  # noqa: BLE001 - same rule as the sinks
            log.exception("audit seen listener failed")


def record(agent: str, action: str, outcome: str = "ok", **fields: Any) -> None:
    if not _enabled:
        return
    entry: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "agent": agent,
        "action": action,
        "outcome": outcome,
    }
    entry.update({k: v for k, v in fields.items() if v is not None})
    log.info(json.dumps(entry, ensure_ascii=False, default=str))
    for sink in list(_sinks):
        try:
            sink(entry)
        except Exception:  # noqa: BLE001 - see _sinks
            log.exception("audit sink failed")
