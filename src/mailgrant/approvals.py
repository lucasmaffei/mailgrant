"""Send approval: an agent whose mail waits for the person.

An agent with `send_approval` doesn't send: its `send` call is queued, the
person approves or rejects it in the web app, and the agent learns the
outcome by asking (`GET /sends/{id}` or the MCP `send_status` tool).

The gateway only knows a queue may exist; the web app registers one (see
web/approvals.py). Without it, a send from such an agent is refused: its
mail never leaves unapproved.
"""

from __future__ import annotations

from typing import Any, Protocol

from .config import MailboxConfig
from .grants import Principal


class ApprovalUnavailable(Exception):
    """The agent needs approval and nothing can approve right now."""


class TooManyPending(Exception):
    """The agent already has as many sends waiting as it may."""


class InvalidSend(ValueError):
    """The send would fail once approved (a bad address, a line break in a header)."""


class Queue(Protocol):
    def submit(
        self, who: Principal, mb: MailboxConfig, request: dict[str, Any], via: str
    ) -> dict[str, Any]: ...

    def status(self, who: Principal, pending_id: str) -> dict[str, Any] | None: ...

    async def wait_status(
        self, who: Principal, pending_id: str, wait: float = 0
    ) -> dict[str, Any] | None: ...

    def mine(self, who: Principal, status: str | None) -> list[dict[str, Any]]: ...


_queue: Queue | None = None


def register(queue: Queue) -> None:
    global _queue
    _queue = queue


def unregister() -> None:
    global _queue
    _queue = None


def queue() -> Queue:
    if _queue is None:
        raise ApprovalUnavailable(
            "this agent's mail needs approval, and the web app that approves it is not running"
        )
    return _queue


def current() -> Queue | None:
    return _queue
