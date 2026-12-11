"""The queue of agent mail waiting for the person's approval.

A send from an agent with `send_approval` lands here instead of going out:

    pending ──approve──▶ sending ──SMTP ok──▶ sent
       │                    └───SMTP failed──▶ failed
       ├──reject──▶ rejected (with the person's note, if any)
       └──deadline──▶ expired

The message itself (subject, bodies, headers) is stored encrypted, and only
until it is decided or expires; what stays is metadata, like an audit line.
Approving re-checks the agent's grant at that moment, and only one of two
racing approvals sends.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from datetime import timedelta
from typing import Any

from .. import audit
from ..approvals import TooManyPending
from ..config import Config, MailboxConfig
from ..grants import Forbidden, NotFound, Principal, agent_principal, check_sender
from ..grants import resolve as grant_resolve
from ..smtp_client import SmtpError
from ..smtp_client import send as smtp_send
from . import i18n
from .crypto import fernet
from .push import Pusher
from .store import Store, iso, now

log = logging.getLogger(__name__)

# An agent stuck in a loop can't fill the queue.
MAX_OPEN = 50
# A send still "sending" after this long was interrupted (the process died).
STUCK_AFTER = timedelta(minutes=10)
MAX_NOTE = 500
FIELDS = (
    "to",
    "cc",
    "bcc",
    "subject",
    "body_text",
    "body_html",
    "from_address",
    "reply_to",
    "in_reply_to",
    "references",
)


class Conflict(Exception):
    """The send was already decided (or expired) by the time this arrived."""


def address(mb: MailboxConfig | None, fallback: str = "") -> str:
    if mb is None:
        return fallback
    return mb.imap.username if mb.imap else mb.smtp.username if mb.smtp else mb.name


class Approvals:
    def __init__(self, cfg: Config, store: Store, pusher: Pusher) -> None:
        assert cfg.web is not None
        self.cfg = cfg
        self.store = store
        self.pusher = pusher
        self.hours = cfg.web.approval_hours
        self.fernet = fernet(cfg.web.data_dir)

    # ── content, sealed ───────────────────────────────────────────────────

    def _seal(self, request: dict[str, Any]) -> bytes:
        return self.fernet.encrypt(json.dumps(request, ensure_ascii=False).encode())

    def content(self, row: Any) -> dict[str, Any] | None:
        if row is None or row["payload"] is None:
            return None
        try:
            return json.loads(self.fernet.decrypt(row["payload"]))
        except Exception:  # noqa: BLE001 - a changed key: it can only be rejected
            log.warning("approvals: cannot decrypt %s (MAILGRANT_SECRET_KEY changed?)", row["id"])
            return None

    # ── the agent's side ──────────────────────────────────────────────────

    def view(self, row: Any) -> dict[str, Any]:
        """What the agent gets back: state and metadata, never the content."""
        status = "pending_approval" if row["status"] in ("pending", "sending") else row["status"]
        out: dict[str, Any] = {
            "pending_id": row["id"],
            "status": status,
            "mailbox": row["mailbox"],
            "to": json.loads(row["rcpts"]),
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "status_url": f"/sends/{row['id']}",
        }
        if row["decided_at"]:
            out["decided_at"] = row["decided_at"]
        if row["status"] == "sent":
            out["message_id"] = row["message_id"]
            if row["error"]:
                out["copy_error"] = row["error"]
        elif row["status"] == "failed":
            out["error"] = row["error"]
        elif row["status"] == "rejected":
            out["reason"] = row["reason"] or ""
        return out

    def submit(
        self, who: Principal, mb: MailboxConfig, request: dict[str, Any], via: str
    ) -> dict[str, Any]:
        if self.store.pending_count(who.name) >= MAX_OPEN:
            audit.record(who.name, "send", "denied", mailbox=mb.name, reason="too_many_pending")
            raise TooManyPending(
                f"{MAX_OPEN} sends are already waiting for approval; wait for them to be decided"
            )
        request = {k: request.get(k) for k in FIELDS}
        rcpts = [*(request["to"] or []), *(request["cc"] or []), *(request["bcc"] or [])]
        row = {
            "id": "ps_" + secrets.token_urlsafe(16),
            "agent": who.name,
            "via": via,
            "mailbox": mb.name,
            "rcpts": json.dumps(rcpts),
            "in_reply_to": request.get("in_reply_to"),
            "payload": self._seal(request),
            "status": "pending",
            "created_at": iso(now()),
            "expires_at": iso(now() + timedelta(hours=self.hours)),
        }
        self.store.add_pending(row)
        audit.record(
            who.name,
            "send",
            "pending",
            mailbox=mb.name,
            to=rcpts,
            pending_id=row["id"],
            in_reply_to=request.get("in_reply_to"),
        )
        self._notify(row, mb, request)
        out = self.view(self.store.pending(row["id"]))
        out["next"] = (
            "Not sent yet: it waits for the person's approval. Check it with "
            "GET /sends/{pending_id} or the send_status tool."
        )
        return out

    def _notify(self, row: dict[str, Any], mb: MailboxConfig, request: dict[str, Any]) -> None:
        lang = i18n.language(self.store)
        payload = {
            "title": i18n.text(lang, "approval_title", agent=row["agent"]),
            "body": i18n.text(
                lang,
                "approval_body",
                mailbox=address(mb),
                to=", ".join(request.get("to") or []),
                subject=request.get("subject") or i18n.text(lang, "no_subject"),
            ),
            "tag": f"approval:{row['id']}",
            "url": f"/app/#/approvals/{row['id']}",
        }
        threading.Thread(target=self.pusher.send_all, args=(payload,), daemon=True).start()

    def status(self, who: Principal, pending_id: str, wait: float = 0) -> dict[str, Any] | None:
        deadline = time.monotonic() + max(0.0, min(wait, 30.0))
        while True:
            self.expire_due()
            row = self.store.pending(pending_id)
            # Another agent's send answers like one that doesn't exist.
            if row is None or row["agent"] != who.name:
                return None
            if row["status"] not in ("pending", "sending") or time.monotonic() >= deadline:
                return self.view(row)
            time.sleep(1)

    def mine(self, who: Principal, status: str | None) -> list[dict[str, Any]]:
        self.expire_due()
        rows = self.store.pending_rows("pending" if status == "pending" else None, agent=who.name)
        return [self.view(r) for r in rows]

    # ── the person's side ─────────────────────────────────────────────────

    def visible(self, person: Principal, row: Any) -> bool:
        mb = self.cfg.get(row["mailbox"])
        return mb is not None and person.can_see(mb)

    def summary(self, row: Any) -> dict[str, Any]:
        mb = self.cfg.get(row["mailbox"])
        content = self.content(row) if row["status"] == "pending" else None
        return {
            "id": row["id"],
            "agent": row["agent"],
            "via": row["via"],
            "status": row["status"],
            "mailbox": row["mailbox"],
            "mailbox_address": address(mb, row["mailbox"]),
            "to": json.loads(row["rcpts"]),
            "subject": content.get("subject") if content else None,
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "decided_at": row["decided_at"],
            "decided_by": row["decided_by"],
            "reason": row["reason"],
            "message_id": row["message_id"],
            "error": row["error"],
        }

    def for_person(self, person: Principal, status: str | None) -> list[dict[str, Any]]:
        self.expire_due()
        rows = self.store.pending_rows("pending" if status == "pending" else None)
        return [self.summary(r) for r in rows if self.visible(person, r)]

    def count_for(self, person: Principal) -> int:
        self.expire_due()
        return sum(1 for r in self.store.pending_rows("pending") if self.visible(person, r))

    def detail(self, person: Principal, pending_id: str) -> dict[str, Any] | None:
        self.expire_due()
        row = self.store.pending(pending_id)
        if row is None or not self.visible(person, row):
            return None
        out = self.summary(row)
        content = self.content(row) or {}
        out.update(
            {
                "cc": content.get("cc") or [],
                "bcc": content.get("bcc") or [],
                "to": content.get("to") or out["to"],
                "subject": content.get("subject"),
                "body_text": content.get("body_text"),
                "html": bool(content.get("body_html")),
                "from_address": content.get("from_address"),
                "reply_to": content.get("reply_to"),
                "in_reply_to": content.get("in_reply_to"),
                "has_content": bool(content),
            }
        )
        return out

    def html(self, person: Principal, pending_id: str) -> str | None:
        row = self.store.pending(pending_id)
        if row is None or not self.visible(person, row):
            return None
        return (self.content(row) or {}).get("body_html")

    def approve(self, person: Principal, pending_id: str) -> dict[str, Any] | None:
        self.expire_due()
        row = self.store.pending(pending_id)
        if row is None or not self.visible(person, row):
            return None
        request = self.content(row)
        if not self.store.move_pending(
            pending_id, ("pending",), "sending", decided_at=iso(now()), decided_by=person.name
        ):
            raise Conflict(self.store.pending(pending_id)["status"])
        audit.record(
            person.name,
            "approve_send",
            mailbox=row["mailbox"],
            target=row["agent"],
            pending_id=pending_id,
        )
        rcpts = json.loads(row["rcpts"])
        # The agent may have lost the right to send since it asked.
        agent = agent_principal(self.cfg, row["agent"])
        try:
            if agent is None or request is None:
                raise Forbidden("the agent was removed or revoked")
            mb = grant_resolve(self.cfg, agent, row["mailbox"])
            agent.require("send")
            if mb.smtp is None:
                raise Forbidden("the mailbox no longer sends")
            check_sender(mb.smtp, request.get("from_address"))
        except (Forbidden, NotFound) as e:
            self.store.move_pending(pending_id, ("sending",), "rejected", reason="grant_changed")
            audit.record(
                row["agent"],
                "send",
                "rejected",
                mailbox=row["mailbox"],
                to=rcpts,
                pending_id=pending_id,
                reason="grant_changed",
                detail=str(e),
            )
            return self.summary(self.store.pending(pending_id))
        copy_to = (mb.imap, mb.smtp.save_copy_to) if mb.imap and mb.smtp.save_copy_to else None
        try:
            result = smtp_send(
                mb.smtp,
                to=list(request.get("to") or []),
                subject=str(request.get("subject") or ""),
                body_text=request.get("body_text"),
                body_html=request.get("body_html"),
                cc=list(request.get("cc") or []),
                bcc=list(request.get("bcc") or []),
                from_address=request.get("from_address"),
                reply_to=request.get("reply_to"),
                in_reply_to=request.get("in_reply_to"),
                references=request.get("references"),
                copy_to=copy_to,
            )
        except (SmtpError, ValueError, OSError) as e:
            self.store.move_pending(pending_id, ("sending",), "failed", error=str(e)[:500])
            audit.record(
                row["agent"],
                "send",
                "error",
                mailbox=row["mailbox"],
                to=rcpts,
                pending_id=pending_id,
                error=str(e),
            )
            return self.summary(self.store.pending(pending_id))
        self.store.move_pending(
            pending_id,
            ("sending",),
            "sent",
            message_id=result.get("message_id"),
            error=result.get("copy_error"),
        )
        # Recorded as the agent's send, so Sent and the marks say who wrote it.
        audit.record(
            row["agent"],
            "send",
            mailbox=row["mailbox"],
            to=rcpts,
            message_id=result.get("message_id"),
            in_reply_to=request.get("in_reply_to"),
            approved_by=person.name,
            pending_id=pending_id,
        )
        return self.summary(self.store.pending(pending_id))

    def reject(self, person: Principal, pending_id: str, note: str = "") -> dict[str, Any] | None:
        self.expire_due()
        row = self.store.pending(pending_id)
        if row is None or not self.visible(person, row):
            return None
        note = " ".join(str(note or "").split())[:MAX_NOTE]
        if not self.store.move_pending(
            pending_id,
            ("pending",),
            "rejected",
            decided_at=iso(now()),
            decided_by=person.name,
            reason=note,
        ):
            raise Conflict(self.store.pending(pending_id)["status"])
        # The note is for the agent; the audit only says there was one.
        audit.record(
            person.name,
            "reject_send",
            mailbox=row["mailbox"],
            target=row["agent"],
            pending_id=pending_id,
            note=bool(note) or None,
        )
        audit.record(
            row["agent"],
            "send",
            "rejected",
            mailbox=row["mailbox"],
            to=json.loads(row["rcpts"]),
            pending_id=pending_id,
        )
        return self.summary(self.store.pending(pending_id))

    def drop_agent(self, name: str) -> None:
        """A revoked or removed agent's open sends are rejected, not left to be approved."""
        for row in self.store.pending_rows("pending", agent=name):
            if self.store.move_pending(
                row["id"], ("pending",), "rejected", decided_at=iso(now()), reason="grant_changed"
            ):
                audit.record(
                    name,
                    "send",
                    "rejected",
                    mailbox=row["mailbox"],
                    to=json.loads(row["rcpts"]),
                    pending_id=row["id"],
                    reason="grant_changed",
                )

    def expire_due(self) -> None:
        for row in self.store.due_pending(STUCK_AFTER):
            rcpts = json.loads(row["rcpts"])
            if row["status"] == "pending":
                if self.store.move_pending(
                    row["id"], ("pending",), "expired", decided_at=iso(now())
                ):
                    audit.record(
                        row["agent"],
                        "send",
                        "expired",
                        mailbox=row["mailbox"],
                        to=rcpts,
                        pending_id=row["id"],
                    )
            elif self.store.move_pending(
                row["id"],
                ("sending",),
                "failed",
                error="interrupted while sending: it may or may not have gone out; "
                "check the Sent folder",
            ):
                audit.record(
                    row["agent"],
                    "send",
                    "error",
                    mailbox=row["mailbox"],
                    to=rcpts,
                    pending_id=row["id"],
                    error="interrupted",
                )
