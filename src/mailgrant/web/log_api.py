"""The full log in the web app: filters, a cursor, an export, and subjects read live.

The log is the audit table, so it holds metadata only (see audit.py). A
subject shown next to an entry is read from IMAP when the page asks for it,
with the signed-in person's own grant, and is never stored, cached or exported.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from .. import audit
from ..config import Config, MailboxConfig
from ..grants import Forbidden, NotFound, Principal
from ..grants import resolve as grant_resolve
from ..imap_client import ImapError, headers_of
from .store import ACTION_GROUPS, OUTCOMES, Store, now

PAGE = 100
EXPORT_MAX = 50_000
SUBJECTS_MAX = 100
# What an export carries: the audit's own columns and a few of its fields.
# Free text (server errors) stays out, so a file passed around says no more
# than the log screen.
COLUMNS = (
    "id",
    "ts",
    "via",
    "agent",
    "action",
    "outcome",
    "mailbox",
    "folder",
    "uid",
    "message_id",
    "in_reply_to",
    "to",
    "reason",
    "pending_id",
    "approved_by",
)
FIELDS = ("folder", "to", "reason", "pending_id", "approved_by", "moved_to", "mailboxes", "target")


def _when(value: str | None, name: str) -> str | None:
    """An ISO time from the browser, as the audit table writes it (UTC, seconds)."""
    if not value:
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as e:
        raise HTTPException(422, f"{name}: not an ISO date") from e
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = ", ".join(str(v) for v in value)
    text = str(value)
    # A spreadsheet runs a cell that starts like a formula; an address can.
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def build_log_router(
    cfg: Config,
    store: Store,
    person: Callable[..., Principal],
    address: Callable[[MailboxConfig], str],
    sent_folder: Callable[[MailboxConfig], str | None],
) -> APIRouter:
    router = APIRouter()

    def filters(
        agent: str | None = Query(None, max_length=200),
        who: str = Query("agents", pattern="^(agents|person|all)$"),
        mailbox: str | None = Query(None, max_length=200),
        action: str | None = Query(None, pattern="^(" + "|".join(ACTION_GROUPS) + ")$"),
        outcome: str | None = Query(None, pattern="^(" + "|".join(OUTCOMES) + ")$"),
        since: str | None = Query(None, max_length=40),
        until: str | None = Query(None, max_length=40),
    ) -> dict[str, Any]:
        return {
            "agent": agent,
            "who": who,
            "mailbox": mailbox,
            "action": action,
            "outcome": outcome,
            "since": _when(since, "since"),
            "until": _when(until, "until"),
        }

    def entry(r: Any) -> dict[str, Any]:
        extra = json.loads(r["fields"] or "{}")
        mb = cfg.get(r["mailbox"] or "")
        out = {
            "id": r["id"],
            "ts": r["ts"],
            "via": r["via"],
            "agent": r["agent"],
            "action": r["action"],
            "outcome": r["outcome"],
            "mailbox": address(mb) if mb else r["mailbox"],
            "mailbox_name": r["mailbox"],
            "uid": r["uid"],
            "message_id": r["message_id"],
            "in_reply_to": r["in_reply_to"],
        }
        out.update({k: extra[k] for k in FIELDS if k in extra})
        return out

    @router.get("/log")
    def log(
        f: dict[str, Any] = Depends(filters),
        before_id: int | None = Query(None, ge=1),
        limit: int = Query(PAGE, ge=1, le=500),
        who: Principal = Depends(person),
    ) -> dict[str, Any]:
        rows = store.audit_log(limit=limit + 1, before_id=before_id, visible=who.mailboxes, **f)
        more = len(rows) > limit
        rows = rows[:limit]
        return {
            "entries": [entry(r) for r in rows],
            "next_before": rows[-1]["id"] if more and rows else None,
            "agents": [a.name for a in cfg.agents],
            "mailboxes": [{"name": m.name, "address": address(m)} for m in who.visible(cfg)],
            "person": who.name,
        }

    @router.get("/log/export")
    def export(
        format: str = Query("csv", pattern="^(csv|json)$"),
        f: dict[str, Any] = Depends(filters),
        who: Principal = Depends(person),
    ) -> StreamingResponse:
        audit.record(
            who.name,
            "log_export",
            format=format,
            filters={k: v for k, v in f.items() if v},
        )
        rows = store.iter_audit_log(EXPORT_MAX, visible=who.mailboxes, **f)

        def as_csv() -> Iterator[str]:
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(COLUMNS)
            for n, r in enumerate(rows):
                e = entry(r)
                w.writerow([_cell(e.get(c)) for c in COLUMNS])
                if n % 200 == 199:
                    yield buf.getvalue()
                    buf.seek(0)
                    buf.truncate()
            yield buf.getvalue()

        def as_json() -> Iterator[str]:
            yield '{"columns": ' + json.dumps(COLUMNS) + ', "entries": ['
            for n, r in enumerate(rows):
                e = entry(r)
                yield ("," if n else "") + "\n" + json.dumps(
                    {c: e.get(c) for c in COLUMNS}, ensure_ascii=False
                )
            yield "\n]}\n"

        day = now().date().isoformat()
        media = "text/csv; charset=utf-8" if format == "csv" else "application/json"
        return StreamingResponse(
            as_csv() if format == "csv" else as_json(),
            media_type=media,
            headers={
                "Content-Disposition": f'attachment; filename="mailgrant-log-{day}.{format}"',
                "Cache-Control": "no-store",
            },
        )

    def readable(who: Principal, name: str) -> MailboxConfig | None:
        try:
            mb = grant_resolve(cfg, who, name)
            who.require("read")
        except (NotFound, Forbidden):
            return None
        return mb if mb.imap is not None else None

    @router.post("/log/subjects")
    def subjects(body: dict = Body(...), who: Principal = Depends(person)) -> dict[str, Any]:
        """Subjects of the entries on screen: read now, sent back, kept nowhere.

        Each item is {key, mailbox, uid, folder} for a message the log points
        at, or {key, mailbox, message_id} for a sent one, found in Sent.
        """
        items = body.get("items")
        if not isinstance(items, list) or len(items) > SUBJECTS_MAX:
            raise HTTPException(422, f"items: a list of at most {SUBJECTS_MAX}")
        groups: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
        for it in items:
            if not isinstance(it, dict) or not isinstance(it.get("mailbox"), str):
                raise HTTPException(422, "each item needs a mailbox")
            if it.get("message_id"):
                groups.setdefault((it["mailbox"], "\0sent"), []).append(it)
            elif it.get("uid"):
                groups.setdefault((it["mailbox"], it.get("folder") or None), []).append(it)
        found: dict[str, dict[str, Any]] = {}
        for (name, folder), group in groups.items():
            mb = readable(who, name)
            if mb is None or mb.imap is None:
                continue
            try:
                if folder == "\0sent":
                    where = sent_folder(mb)
                    if where is None:
                        continue
                    heads = headers_of(
                        mb.imap, where, message_ids=[str(i["message_id"]) for i in group]
                    )
                    by_id = {h["message_id"]: h for h in heads}
                    for i in group:
                        if (h := by_id.get(str(i["message_id"]))) is not None:
                            found[str(i.get("key"))] = h
                else:
                    heads = headers_of(mb.imap, folder, uids=[str(i["uid"]) for i in group])
                    by_uid = {h["uid"]: h for h in heads}
                    for i in group:
                        if (h := by_uid.get(str(i["uid"]))) is not None:
                            found[str(i.get("key"))] = h
            except (ImapError, ValueError):
                continue  # that mailbox shows no subjects; the log itself is unaffected
        return {"found": found}

    return router
