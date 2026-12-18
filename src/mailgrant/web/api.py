"""JSON API behind the web app, under /app/api.

The signed-in person is a Principal like any agent (`web.user` in the config),
so every mail call here goes through the same grants and audit as MCP and
REST. Sessions are a random token in an HttpOnly, SameSite=Strict cookie;
changing requests also need the X-Mailgrant header and a matching Origin.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from .. import __version__, audit
from ..config import Config, ImapConfig, MailboxConfig
from ..grants import Forbidden, NotFound, Principal, check_sender
from ..grants import resolve as grant_resolve
from ..grants import select_imap, web_principal
from ..imap_client import ImapError, append_message, delete_draft
from ..imap_client import delete_message as imap_delete
from ..imap_client import fetch_attachment as imap_attachment
from ..imap_client import fetch_attachments
from ..imap_client import fetch_message as imap_fetch
from ..imap_client import fetch_raw, fetch_thread, html_body, list_messages, mailbox_status
from ..imap_client import mark_seen as imap_mark_seen
from ..imap_client import message_ids, move_to
from ..imap_client import search_messages as imap_search
from ..imap_client import set_flags, special_folder
from ..imap_client import unified_search as imap_unified_search
from ..smtp_client import SmtpError, build_message
from ..smtp_client import send as smtp_send
from . import html_view, i18n
from .approvals import Approvals, Conflict
from .managed import Managed
from .push import Pusher
from .store import Store, now

SESSION_COOKIE = "mg_session"
CSRF_HEADER = "x-mailgrant"
log = logging.getLogger(__name__)

INVITE_TTL = timedelta(minutes=30)
# What one message may carry in attachments, uploaded or forwarded.
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_SIGNATURE = 2000
# action -> (scope, audit action). Archiving only moves mail, so it is "mark";
# the trash stays behind "delete", as for agents.
BATCH_ACTIONS = {
    "seen": ("mark", "mark_seen"),
    "unseen": ("mark", "mark_seen"),
    "flag": ("mark", "flag"),
    "unflag": ("mark", "flag"),
    "archive": ("mark", "archive"),
    "trash": ("delete", "delete_message"),
}
_CTYPE_RE = re.compile(r"^[\w.+-]+/[\w.+-]+$")
# Stands in for an invite hash on a challenge started with web.setup_code.
SETUP_MARK = "setup-code"
MARK_WINDOW = timedelta(days=60)
# How long a passkey check counts for sensitive changes (mailboxes, agents).
CONFIRM_WINDOW = timedelta(minutes=5)


def build_router(
    cfg: Config,
    store: Store,
    pusher: Pusher,
    managed: Managed | None = None,
    approvals: Approvals | None = None,
) -> APIRouter:
    assert cfg.web is not None
    web = cfg.web
    origin = web.origin
    rp_id = urlparse(origin).hostname or "localhost"
    secure_cookie = origin.startswith("https://")
    user_id = hashlib.sha256(web.user.name.encode()).digest()[:16]
    router = APIRouter(prefix="/app/api")

    # ── guards ────────────────────────────────────────────────────────────

    def same_origin(request: Request) -> None:
        if request.method in ("GET", "HEAD"):
            return
        if request.headers.get(CSRF_HEADER) != "1":
            raise HTTPException(403, "missing X-Mailgrant header")
        sent = request.headers.get("origin")
        if sent is not None and sent.rstrip("/") != origin:
            raise HTTPException(403, "cross-origin request refused")

    def person(request: Request) -> Principal:
        same_origin(request)
        token = request.cookies.get(SESSION_COOKIE)
        if not token or not store.session_valid(token):
            raise HTTPException(401, "not signed in")
        return web_principal(cfg)

    def confirmed(request: Request) -> None:
        """Sensitive changes need a passkey check from the last few minutes."""
        token = request.cookies.get(SESSION_COOKIE) or ""
        if not store.session_confirmed(token, CONFIRM_WINDOW):
            raise HTTPException(403, "confirm")

    def open_session(response: Response, request: Request) -> None:
        token = store.create_session(web.session_days, request.headers.get("user-agent"))
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=web.session_days * 86400,
            httponly=True,
            secure=secure_cookie,
            samesite="strict",
            path="/app",
        )

    def mailbox(who: Principal, name: str, scope: str, action: str, **fields: Any) -> MailboxConfig:
        try:
            mb = grant_resolve(cfg, who, name)
            who.require(scope)
        except NotFound as e:
            raise HTTPException(404, str(e)) from e
        except Forbidden as e:
            audit.record(who.name, action, "denied", mailbox=name, reason="scope", **fields)
            raise HTTPException(403, str(e)) from e
        if mb.imap is None and scope != "send":
            raise HTTPException(409, f"mailbox {mb.name!r} has no IMAP configured")
        return mb

    def imap_of(mb: MailboxConfig) -> ImapConfig:
        if mb.imap is None:
            raise HTTPException(409, f"mailbox {mb.name!r} has no IMAP configured")
        return mb.imap

    def address(mb: MailboxConfig) -> str:
        return mb.imap.username if mb.imap else mb.smtp.username if mb.smtp else mb.name

    special_cache: dict[tuple[str, str], str] = {}

    def special(mb: MailboxConfig, kind: str) -> str | None:
        """Drafts/Sent folder of a mailbox, looked up once per process."""
        key = (mb.name, kind)
        if key not in special_cache:
            if kind == "sent" and mb.smtp is not None and mb.smtp.save_copy_to:
                found: str | None = mb.smtp.save_copy_to
            else:
                found = special_folder(imap_of(mb), kind)
            if found is None:
                return None  # not cached: the folder may be created later
            special_cache[key] = found
        return special_cache[key]

    def addrs(body: dict, key: str) -> list[str]:
        value = body.get(key) or []
        if isinstance(value, str):
            value = [value]
        out = [str(x).strip() for x in value if str(x).strip()]
        if len(out) > 100:
            raise HTTPException(422, f"too many addresses in {key}")
        if any(ch in a for a in out for ch in "\r\n"):
            raise HTTPException(422, f"invalid address in {key}")
        return out

    def resolve_attachments(who: Principal, items: Any) -> list[tuple[str, str, bytes]]:
        """Uploaded files ({filename, content_type, data}) and attachments of
        mail the person can read ({ref: {mailbox, folder, uid, index}}), in order."""
        if not items:
            return []
        if not isinstance(items, list) or len(items) > 50:
            raise HTTPException(422, "attachments must be a list of up to 50")
        slots: list[tuple[str, str, bytes] | None] = [None] * len(items)
        refs: dict[tuple[str, str | None, str], list[tuple[int, int]]] = {}
        for pos, item in enumerate(items):
            if not isinstance(item, dict):
                raise HTTPException(422, "invalid attachment")
            if item.get("data") is not None:
                try:
                    data = base64.b64decode(str(item["data"]), validate=True)
                except (binascii.Error, ValueError) as e:
                    raise HTTPException(422, "attachment data is not base64") from e
                ctype = str(item.get("content_type") or "")
                name = "".join(
                    ch
                    for ch in str(item.get("filename") or "")
                    if ch.isprintable() and ch not in '/\\"'
                )
                slots[pos] = (
                    name.strip()[:200] or "anexo",
                    ctype if _CTYPE_RE.match(ctype) else "application/octet-stream",
                    data,
                )
                continue
            ref = item.get("ref")
            if not isinstance(ref, dict):
                raise HTTPException(422, "invalid attachment")
            try:
                index = int(ref.get("index"))
            except (TypeError, ValueError) as e:
                raise HTTPException(422, "invalid attachment index") from e
            key = (
                str(ref.get("mailbox") or ""),
                ref.get("folder") or None,
                str(ref.get("uid") or ""),
            )
            refs.setdefault(key, []).append((pos, index))
        for (name, folder, uid), wanted in refs.items():
            mb = mailbox(who, name, "read", "get_attachment", uid=uid)
            try:
                got = fetch_attachments(imap_of(mb), uid, [i for _, i in wanted], folder=folder)
            except ImapError as e:
                raise HTTPException(404, f"attachment not found: {e}") from e
            for (pos, _), att in zip(wanted, got):
                slots[pos] = att
        done = [a for a in slots if a is not None]
        if sum(len(a[2]) for a in done) > MAX_ATTACHMENT_BYTES:
            raise HTTPException(413, "attachments are over 25 MB")
        return done

    # ── session & passkeys ────────────────────────────────────────────────

    def setup_code_open() -> bool:
        # The setup code only bootstraps: once any passkey exists it stops
        # working, so a leaked .env can't add a device later.
        return bool(web.setup_code) and not store.credentials()

    def is_setup_code(value: str) -> bool:
        return (
            setup_code_open()
            and web.setup_code is not None
            and hmac.compare_digest(value.encode(), web.setup_code.encode())
        )

    @router.get("/auth/state")
    def auth_state(request: Request) -> dict[str, Any]:
        token = request.cookies.get(SESSION_COOKIE)
        return {
            "authenticated": bool(token and store.session_valid(token)),
            "has_passkeys": bool(store.credentials()),
            "setup_code": setup_code_open(),
            "user": web.user.name,
        }

    @router.post("/auth/register/options")
    def register_options(request: Request, body: dict = Body(...)) -> dict[str, Any]:
        same_origin(request)
        invite = str(body.get("invite") or "")
        token = request.cookies.get(SESSION_COOKIE)
        signed_in = bool(token and store.session_valid(token))
        # A signed-in person may add a device directly; anyone else needs an
        # invite, or the setup code while there is no passkey yet.
        by_setup = not signed_in and is_setup_code(invite.strip())
        if not signed_in and not by_setup and not store.invite_valid(invite):
            raise HTTPException(403, "invite missing, used or expired")
        options = generate_registration_options(
            rp_id=rp_id,
            rp_name="mailgrant",
            user_id=user_id,
            user_name=web.user.name,
            user_display_name=web.user.name,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=[
                PublicKeyCredentialDescriptor(id=base64url_to_bytes(c["id"]))
                for c in store.credentials()
            ],
        )
        invite_hash = (
            None
            if signed_in
            else SETUP_MARK if by_setup else hashlib.sha256(invite.encode()).hexdigest()
        )
        cid = store.put_challenge("register", options.challenge, invite_hash)
        return {"challenge_id": cid, "options": json.loads(options_to_json(options))}

    @router.post("/auth/register/verify")
    def register_verify(request: Request, response: Response, body: dict = Body(...)) -> dict:
        same_origin(request)
        row = store.take_challenge(str(body.get("challenge_id") or ""), "register")
        if row is None:
            raise HTTPException(400, "challenge expired, start again")
        try:
            verified = verify_registration_response(
                credential=body.get("credential") or {},
                expected_challenge=row["challenge"],
                expected_rp_id=rp_id,
                expected_origin=origin,
                require_user_verification=True,
            )
        except Exception as e:  # noqa: BLE001 - library raises several types
            raise HTTPException(400, f"passkey not accepted: {e}") from e
        if row["invite_hash"] == SETUP_MARK:
            if not setup_code_open():
                raise HTTPException(403, "setup code no longer works: a passkey already exists")
        elif row["invite_hash"] is not None and not store.use_invite(row["invite_hash"]):
            raise HTTPException(403, "invite already used or expired")
        transports = (body.get("credential") or {}).get("response", {}).get("transports") or []
        name = str(body.get("name") or "Passkey")[:60]
        store.add_credential(
            bytes_to_base64url(verified.credential_id),
            verified.credential_public_key,
            verified.sign_count,
            name,
            [str(t) for t in transports],
        )
        audit.record(
            web.user.name,
            "passkey_added",
            via_web=True,
            device=name,
            by="setup_code" if row["invite_hash"] == SETUP_MARK else None,
        )
        open_session(response, request)
        return {"ok": True}

    @router.post("/auth/login/options")
    def login_options(request: Request) -> dict[str, Any]:
        same_origin(request)
        options = generate_authentication_options(
            rp_id=rp_id, user_verification=UserVerificationRequirement.REQUIRED
        )
        cid = store.put_challenge("login", options.challenge)
        return {"challenge_id": cid, "options": json.loads(options_to_json(options))}

    @router.post("/auth/login/verify")
    def login_verify(request: Request, response: Response, body: dict = Body(...)) -> dict:
        same_origin(request)
        row = store.take_challenge(str(body.get("challenge_id") or ""), "login")
        credential = body.get("credential") or {}
        cred = store.credential(str(credential.get("id") or ""))
        if row is None or cred is None:
            raise HTTPException(401, "passkey not recognized")
        try:
            verified = verify_authentication_response(
                credential=credential,
                expected_challenge=row["challenge"],
                expected_rp_id=rp_id,
                expected_origin=origin,
                credential_public_key=cred["public_key"],
                credential_current_sign_count=cred["sign_count"],
                require_user_verification=True,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(401, f"passkey not accepted: {e}") from e
        store.touch_credential(cred["id"], verified.new_sign_count)
        open_session(response, request)
        return {"ok": True}

    @router.post("/auth/confirm/options")
    def confirm_options(request: Request, who: Principal = Depends(person)) -> dict[str, Any]:
        options = generate_authentication_options(
            rp_id=rp_id,
            user_verification=UserVerificationRequirement.REQUIRED,
            allow_credentials=[
                PublicKeyCredentialDescriptor(id=base64url_to_bytes(c["id"]))
                for c in store.credentials()
            ],
        )
        cid = store.put_challenge("confirm", options.challenge)
        return {"challenge_id": cid, "options": json.loads(options_to_json(options))}

    @router.post("/auth/confirm/verify")
    def confirm_verify(
        request: Request, body: dict = Body(...), who: Principal = Depends(person)
    ) -> dict:
        row = store.take_challenge(str(body.get("challenge_id") or ""), "confirm")
        credential = body.get("credential") or {}
        cred = store.credential(str(credential.get("id") or ""))
        if row is None or cred is None:
            raise HTTPException(401, "passkey not recognized")
        try:
            verified = verify_authentication_response(
                credential=credential,
                expected_challenge=row["challenge"],
                expected_rp_id=rp_id,
                expected_origin=origin,
                credential_public_key=cred["public_key"],
                credential_current_sign_count=cred["sign_count"],
                require_user_verification=True,
            )
        except Exception as e:  # noqa: BLE001
            raise HTTPException(401, f"passkey not accepted: {e}") from e
        store.touch_credential(cred["id"], verified.new_sign_count)
        store.confirm_session(request.cookies.get(SESSION_COOKIE) or "")
        return {"ok": True}

    @router.post("/auth/logout")
    def logout(request: Request, response: Response) -> dict:
        same_origin(request)
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            store.end_session(token)
        response.delete_cookie(SESSION_COOKIE, path="/app")
        return {"ok": True}

    @router.get("/passkeys")
    def passkeys(who: Principal = Depends(person)) -> dict[str, Any]:
        return {
            "passkeys": [
                {
                    "id": c["id"],
                    "name": c["name"],
                    "created_at": c["created_at"],
                    "last_used_at": c["last_used_at"],
                }
                for c in store.credentials()
            ]
        }

    @router.delete("/passkeys/{cred_id}")
    def delete_passkey(cred_id: str, who: Principal = Depends(person)) -> dict:
        if len(store.credentials()) <= 1:
            raise HTTPException(409, "this is the only passkey; add another device first")
        if not store.delete_credential(cred_id):
            raise HTTPException(404, "passkey not found")
        audit.record(who.name, "passkey_removed", via_web=True)
        return {"ok": True}

    @router.post("/invites")
    def create_invite(who: Principal = Depends(person)) -> dict[str, Any]:
        token = store.create_invite(INVITE_TTL)
        return {"url": f"{origin}/app/#/invite/{token}", "expires_in_minutes": 30}

    # ── mail ──────────────────────────────────────────────────────────────

    def marks() -> tuple[dict[tuple[str, str], str], dict[str, str]]:
        read: dict[tuple[str, str], str] = {}
        replied: dict[str, str] = {}
        for r in store.agent_marks(now() - MARK_WINDOW):
            if r["action"] == "get_message" and r["mailbox"] and r["uid"]:
                read[(r["mailbox"], str(r["uid"]))] = r["agent"]
            elif r["action"] == "send" and r["in_reply_to"]:
                replied[r["in_reply_to"]] = r["agent"]
        return read, replied

    def summary(m: dict[str, Any], read, replied) -> dict[str, Any]:
        name, addr = parseaddr(m.get("from") or "")
        try:
            ts = parsedate_to_datetime(m.get("date") or "").timestamp()
        except (TypeError, ValueError):
            ts = 0
        mark = None
        if m.get("message_id") and m["message_id"] in replied:
            mark = {"agent": replied[m["message_id"]], "what": "replied"}
        elif (m.get("mailbox"), str(m.get("uid"))) in read:
            mark = {"agent": read[(m["mailbox"], str(m["uid"]))], "what": "read"}
        return {
            "uid": m.get("uid"),
            "mailbox": m.get("mailbox"),
            "mailbox_address": m.get("mailbox_address"),
            "from": name or addr,
            "from_address": addr,
            "subject": m.get("subject") or "",
            "date": m.get("date"),
            "ts": ts,
            "unread": "\\Seen" not in (m.get("flags") or []),
            "flagged": "\\Flagged" in (m.get("flags") or []),
            "message_id": m.get("message_id"),
            "mark": mark,
            "count": 1,
            "members": [str(m.get("uid"))],
        }

    def threaded(msgs: list[dict[str, Any]], read, replied) -> list[dict[str, Any]]:
        """One row per conversation, newest first.

        Messages are linked when they share any Message-ID, In-Reply-To or
        References id (union-find), so a reply that only names its parent still
        lands with the rest. Conversations never span mailboxes.
        """
        parent: dict[str, str] = {}

        def find(x: str) -> str:
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        nodes = []
        for m in msgs:
            box = m.get("mailbox") or ""
            own = f"{box}|uid:{m.get('uid')}"
            find(own)
            for mid in message_ids(m.get("message_id"), m.get("in_reply_to"), m.get("references")):
                parent[find(own)] = find(f"{box}|{mid}")
            nodes.append(own)
        groups: dict[str, list[dict[str, Any]]] = {}
        for m, own in zip(msgs, nodes):
            groups.setdefault(find(own), []).append(m)
        out = []
        for members in groups.values():
            rows = [summary(x, read, replied) for x in members]
            row = dict(rows[0])
            row["unread"] = any(r["unread"] for r in rows)
            row["flagged"] = any(r["flagged"] for r in rows)
            row["mark"] = next((r["mark"] for r in rows if r["mark"]), None)
            row["count"] = len(rows)
            row["members"] = [r["uid"] for r in rows]
            out.append(row)
        return out

    @router.get("/me")
    def me(who: Principal = Depends(person)) -> dict[str, Any]:
        boxes = []
        for mb in who.visible(cfg):
            froms = []
            if mb.smtp is not None:
                froms = [mb.smtp.from_address] + [a for a in mb.smtp.allowed_from]
            boxes.append(
                {
                    "name": mb.name,
                    "address": address(mb),
                    "imap": mb.imap is not None,
                    "smtp": mb.smtp is not None,
                    "from_options": froms,
                }
            )
        return {
            "user": who.name,
            "scopes": sorted(who.scopes),
            "mailboxes": boxes,
            "version": __version__,
            "manage": managed is not None,
        }

    @router.get("/counts")
    def counts(who: Principal = Depends(person)) -> dict[str, Any]:
        targets = [m for m in who.visible(cfg) if m.imap is not None]

        def one(mb: MailboxConfig) -> tuple[str, int | None]:
            try:
                st = mailbox_status(mb.imap)  # type: ignore[arg-type]
                return mb.name, st["unseen"]
            except (ImapError, OSError):
                return mb.name, None

        with ThreadPoolExecutor(max_workers=max(1, len(targets))) as ex:
            unseen = dict(ex.map(one, targets))
        return {
            "unseen": unseen,
            "total": sum(v for v in unseen.values() if v),
            "pending_approvals": approvals.count_for(who) if approvals else 0,
        }

    @router.get("/inbox")
    def inbox(
        who: Principal = Depends(person),
        mailbox: str | None = Query(None),
        q: str | None = Query(None, max_length=200),
        unseen: bool | None = Query(None),
        view: str = Query("inbox", pattern="^(inbox|starred|sent)$"),
        limit: int = Query(40, ge=1, le=500),
    ) -> dict[str, Any]:
        try:
            who.require("read")
            targets = select_imap(cfg, who, None if mailbox in (None, "", "all") else mailbox)
        except Forbidden as e:
            raise HTTPException(403, str(e)) from e
        except NotFound as e:
            raise HTTPException(404, str(e)) from e
        if view == "sent":
            return sent_list(targets, q or None, limit)
        starred = view == "starred"
        result = imap_unified_search(
            targets, limit=limit, text=q or None, unseen=unseen, flagged=starred or None
        )
        read, replied = marks()
        if not starred and store.get_pref("threads", True):
            rows = threaded(result["messages"], read, replied)
        else:
            rows = [summary(m, read, replied) for m in result["messages"]]
        return {"messages": rows, "fetched": len(result["messages"]), "errors": result["errors"]}

    def sent_list(targets: list[MailboxConfig], q: str | None, limit: int) -> dict[str, Any]:
        """What went out of each mailbox, newest first, with who sent it.

        Everything sent through mailgrant is filed in the mailbox's Sent folder
        (smtp.save_copy_to), by agents and by the web app alike; mail sent from
        other apps shows up too when they use the same folder.
        """

        def one(mb: MailboxConfig) -> tuple[MailboxConfig, str | None, list[dict], str | None]:
            try:
                folder = special(mb, "sent")
                if folder is None:
                    return mb, None, [], None
                return (
                    mb,
                    folder,
                    imap_search(imap_of(mb), folder=folder, limit=limit, text=q),
                    None,
                )
            except (ImapError, OSError) as e:
                return mb, None, [], str(e)

        msgs, errors = [], []
        with ThreadPoolExecutor(max_workers=max(1, len(targets))) as ex:
            for mb, folder, found, err in ex.map(one, targets):
                if err:
                    errors.append({"mailbox": mb.name, "error": err})
                for m in found:
                    m.update(mailbox=mb.name, mailbox_address=address(mb), folder=folder)
                    msgs.append(m)
        by = store.senders([m.get("message_id") or "" for m in msgs])
        rows = []
        for m in msgs:
            try:
                ts = parsedate_to_datetime(m.get("date") or "").timestamp()
            except (TypeError, ValueError):
                ts = 0
            to = getaddresses([m.get("to") or ""])
            sender = by.get(m.get("message_id") or "")
            rows.append(
                {
                    "uid": m.get("uid"),
                    "mailbox": m["mailbox"],
                    "mailbox_address": m["mailbox_address"],
                    "folder": m["folder"],
                    "to": [n or a for n, a in to if a],
                    "subject": m.get("subject") or "",
                    "date": m.get("date"),
                    "ts": ts,
                    "unread": False,
                    "flagged": "\\Flagged" in (m.get("flags") or []),
                    "message_id": m.get("message_id"),
                    "sent_by": sender[0] if sender and sender[1] == "agent" else None,
                    "by_you": bool(sender and sender[1] == "person"),
                    "count": 1,
                    "members": [str(m.get("uid"))],
                }
            )
        rows.sort(key=lambda r: r["ts"], reverse=True)
        return {"messages": rows[:limit], "fetched": len(rows), "errors": errors}

    @router.get("/messages/{name}/{uid}")
    def message(
        name: str, uid: str, folder: str | None = None, who: Principal = Depends(person)
    ) -> dict[str, Any]:
        mb = mailbox(who, name, "read", "get_message", uid=uid)
        try:
            msg = imap_fetch(imap_of(mb), uid, folder=folder, reader=True)
        except ImapError as e:
            raise HTTPException(502, str(e)) from e
        audit.record(who.name, "get_message", mailbox=mb.name, uid=uid, folder=folder)
        sender, sender_addr = parseaddr(msg.get("from") or "")
        history = []
        for r in store.agent_marks(now() - MARK_WINDOW):
            if r["action"] == "get_message" and r["mailbox"] == mb.name and str(r["uid"]) == uid:
                history.append({"agent": r["agent"], "what": "read", "ts": r["ts"]})
            elif (
                r["action"] == "send"
                and msg.get("message_id")
                and r["in_reply_to"] == msg["message_id"]
            ):
                history.append({"agent": r["agent"], "what": "replied", "ts": r["ts"]})
        return {
            "uid": uid,
            "mailbox": mb.name,
            "mailbox_address": address(mb),
            "from": sender or sender_addr,
            "from_address": sender_addr,
            "to": msg.get("to"),
            "cc": msg.get("cc"),
            "subject": msg.get("subject") or "",
            "date": msg.get("date"),
            "message_id": msg.get("message_id"),
            "references": msg.get("references"),
            "body": msg.get("body_reader") or msg.get("body_text") or "",
            "html": bool(msg.get("body_html")),
            "remote_images": html_view.has_remote(msg.get("body_html")),
            "attachments": msg.get("attachments") or [],
            "agents": history,
            "can": {
                "reply": who.has("send") and mb.smtp is not None,
                "mark": who.has("mark"),
                "trash": who.has("delete"),
            },
        }

    @router.get("/messages/{name}/{uid}/html")
    def message_html(
        name: str,
        uid: str,
        folder: str | None = None,
        images: bool = False,
        who: Principal = Depends(person),
    ) -> Response:
        """The HTML body as its own sandboxed document, for the reading frame."""
        mb = mailbox(who, name, "read", "get_message", uid=uid)
        try:
            msg = fetch_raw(imap_of(mb), uid, folder=folder)
        except ImapError as e:
            raise HTTPException(404, str(e)) from e
        html = html_body(msg)
        if html is None:
            raise HTTPException(404, "this message has no HTML body")
        return Response(
            html_view.document(html, html_view.inline_parts(msg), images=images),
            media_type="text/html; charset=utf-8",
            headers={
                "content-security-policy": html_view.policy(images),
                "x-frame-options": "SAMEORIGIN",
                # The same message is drawn again on every re-render of the app.
                "cache-control": "private, max-age=600",
            },
        )

    @router.get("/messages/{name}/{uid}/attachments/{index}")
    def attachment(
        name: str,
        uid: str,
        index: int,
        folder: str | None = None,
        who: Principal = Depends(person),
    ) -> Response:
        mb = mailbox(who, name, "read", "get_attachment", uid=uid)
        try:
            filename, ctype, payload = imap_attachment(imap_of(mb), uid, index, folder=folder)
        except ImapError as e:
            raise HTTPException(404, str(e)) from e
        safe = "".join(ch for ch in filename if ch.isprintable() and ch not in '"\\') or "anexo"
        # Always a download: an attachment rendered inline could run script in our origin.
        return Response(
            payload,
            media_type="application/octet-stream" if ctype.startswith("text/") else ctype,
            headers={
                "Content-Disposition": f'attachment; filename="{safe}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post("/messages/{name}/{uid}/seen")
    def seen(
        name: str, uid: str, body: dict = Body(default={}), who: Principal = Depends(person)
    ) -> dict:
        mb = mailbox(who, name, "mark", "mark_seen", uid=uid)
        flag = bool(body.get("seen", True))
        try:
            imap_mark_seen(imap_of(mb), uid, folder=body.get("folder"), seen=flag)
        except ImapError as e:
            raise HTTPException(502, str(e)) from e
        audit.record(who.name, "mark_seen", mailbox=mb.name, uid=uid, seen=flag)
        return {"ok": True}

    @router.post("/messages/{name}/{uid}/trash")
    def trash(
        name: str, uid: str, body: dict = Body(default={}), who: Principal = Depends(person)
    ) -> dict:
        mb = mailbox(who, name, "delete", "delete_message", uid=uid)
        try:
            result = imap_delete(imap_of(mb), uid, folder=body.get("folder"), permanent=False)
        except ImapError as e:
            raise HTTPException(502, str(e)) from e
        audit.record(
            who.name, "delete_message", mailbox=mb.name, uid=uid, moved_to=result.get("moved_to")
        )
        return result

    @router.post("/send")
    def send(body: dict = Body(...), who: Principal = Depends(person)) -> dict[str, Any]:
        mb = mailbox(who, str(body.get("mailbox") or ""), "send", "send")
        if mb.smtp is None:
            raise HTTPException(409, f"mailbox {mb.name!r} has no SMTP configured")
        to, cc, bcc = addrs(body, "to"), addrs(body, "cc"), addrs(body, "bcc")
        if not to:
            raise HTTPException(422, "at least one recipient")
        try:
            check_sender(mb.smtp, body.get("from_address"))
        except Forbidden as e:
            raise HTTPException(403, str(e)) from e
        attachments = resolve_attachments(who, body.get("attachments"))
        copy_to = (mb.imap, mb.smtp.save_copy_to) if mb.imap and mb.smtp.save_copy_to else None
        try:
            result = smtp_send(
                mb.smtp,
                to=to,
                cc=cc,
                bcc=bcc,
                subject=str(body.get("subject") or ""),
                body_text=str(body.get("body_text") or ""),
                from_address=body.get("from_address") or None,
                in_reply_to=body.get("in_reply_to") or None,
                references=body.get("references") or None,
                copy_to=copy_to,
                attachments=attachments,
            )
        except (SmtpError, ValueError) as e:
            raise HTTPException(502, str(e)) from e
        audit.record(
            who.name,
            "send",
            mailbox=mb.name,
            to=to + cc + bcc,
            message_id=result.get("message_id"),
            in_reply_to=body.get("in_reply_to"),
            attachments=len(attachments) or None,
        )
        draft = body.get("draft")
        if isinstance(draft, dict) and draft.get("uid"):
            # The draft became this message; a leftover would look unsent.
            try:
                old = composer(who, str(draft.get("mailbox") or ""))
                delete_draft(imap_of(old), str(draft["uid"]), drafts_folder(old))
            except (HTTPException, ImapError) as e:
                result["draft_error"] = getattr(e, "detail", None) or str(e)
        return result

    # ── conversations & batch actions ─────────────────────────────────────

    @router.get("/thread/{name}/{uid}")
    def thread(
        name: str, uid: str, folder: str | None = None, who: Principal = Depends(person)
    ) -> dict[str, Any]:
        mb = mailbox(who, name, "read", "get_message", uid=uid)
        imap = imap_of(mb)
        here = folder or imap.default_folder
        sent_folder = special(mb, "sent")
        try:
            msgs = fetch_thread(
                imap,
                uid,
                folder=here,
                sent_folder=mb.smtp.save_copy_to if mb.smtp else None,
                related=bool(store.get_pref("threads", True)),
            )
        except ImapError as e:
            raise HTTPException(502, str(e)) from e
        audit.record(who.name, "get_message", mailbox=mb.name, uid=uid, folder=folder)
        ids = {m.get("message_id") for m in msgs if m.get("message_id")}
        uids = {str(m["uid"]) for m in msgs if m["folder"] == here}
        history = []
        for r in store.agent_marks(now() - MARK_WINDOW):
            if r["action"] == "get_message" and r["mailbox"] == mb.name and str(r["uid"]) in uids:
                history.append({"agent": r["agent"], "what": "read", "ts": r["ts"]})
            elif r["action"] == "send" and r["in_reply_to"] in ids:
                history.append({"agent": r["agent"], "what": "replied", "ts": r["ts"]})
        out = []
        for m in msgs:
            sender, sender_addr = parseaddr(m.get("from") or "")
            try:
                ts = parsedate_to_datetime(m.get("date") or "").timestamp()
            except (TypeError, ValueError):
                ts = 0
            out.append(
                {
                    "uid": str(m["uid"]),
                    "folder": m["folder"],
                    "sent": m["folder"] == sent_folder,
                    "opened": m["folder"] == here and str(m["uid"]) == uid,
                    "from": sender or sender_addr,
                    "from_address": sender_addr,
                    "from_raw": m.get("from"),
                    "reply_to": m.get("reply_to"),
                    "to": m.get("to"),
                    "cc": m.get("cc"),
                    "subject": m.get("subject") or "",
                    "date": m.get("date"),
                    "ts": ts,
                    "message_id": m.get("message_id"),
                    "references": m.get("references"),
                    "body": m.get("body_reader") or m.get("body_text") or "",
                    "html": bool(m.get("body_html")),
                    "remote_images": html_view.has_remote(m.get("body_html")),
                    "attachments": m.get("attachments") or [],
                    "unread": "\\Seen" not in (m.get("flags") or []),
                    "flagged": "\\Flagged" in (m.get("flags") or []),
                }
            )
        return {
            "mailbox": mb.name,
            "mailbox_address": address(mb),
            "folder": here,
            "messages": out,
            # The messages the toolbar acts on: the ones in the folder it was opened from.
            "members": [m["uid"] for m in out if m["folder"] == here],
            "agents": history,
            "can": {
                "reply": who.has("send") and mb.smtp is not None,
                "mark": who.has("mark"),
                "archive": who.has("mark"),
                "trash": who.has("delete"),
            },
        }

    @router.post("/batch")
    def batch(body: dict = Body(...), who: Principal = Depends(person)) -> dict[str, Any]:
        action = str(body.get("action") or "")
        if action not in BATCH_ACTIONS:
            raise HTTPException(422, f"unknown action {action!r}")
        scope, audit_action = BATCH_ACTIONS[action]
        items = body.get("items")
        if not isinstance(items, list) or not items or len(items) > 500:
            raise HTTPException(422, "items must list 1 to 500 messages")
        by_box: dict[str, list[str]] = {}
        for it in items:
            if not isinstance(it, dict):
                raise HTTPException(422, "each item is {mailbox, uid}")
            by_box.setdefault(str(it.get("mailbox") or ""), []).append(str(it.get("uid") or ""))
        folder = body.get("folder") or None
        boxes = {
            name: mailbox(who, name, scope, audit_action, uids=u) for name, u in by_box.items()
        }
        moved: dict[str, str] = {}
        errors: list[dict[str, str]] = []
        for name, uids in by_box.items():
            mb = boxes[name]
            fields: dict[str, Any] = {}
            try:
                if action in ("seen", "unseen"):
                    set_flags(imap_of(mb), uids, "seen", action == "seen", folder=folder)
                    fields["seen"] = action == "seen"
                elif action in ("flag", "unflag"):
                    set_flags(imap_of(mb), uids, "flagged", action == "flag", folder=folder)
                    fields["flagged"] = action == "flag"
                else:
                    r = move_to(imap_of(mb), uids, action, folder=folder)
                    moved[mb.name] = fields["moved_to"] = r["moved_to"]
            # OSError: a server that refuses or drops the connection. Like the
            # inbox and Sent views, the other mailboxes still get their change.
            except (ImapError, OSError) as e:
                audit.record(who.name, audit_action, "error", mailbox=mb.name, uids=uids)
                errors.append({"mailbox": mb.name, "error": str(e)})
                continue
            one = len(uids) == 1
            audit.record(
                who.name,
                audit_action,
                mailbox=mb.name,
                uid=uids[0] if one else None,
                uids=None if one else uids,
                **fields,
            )
        if errors and len(errors) == len(by_box):
            raise HTTPException(502, "; ".join(f"{e['mailbox']}: {e['error']}" for e in errors))
        return {"ok": True, "moved_to": moved, "errors": errors}

    # ── drafts ────────────────────────────────────────────────────────────

    def composer(who: Principal, name: str) -> MailboxConfig:
        mb = mailbox(who, name, "send", "draft")
        if mb.smtp is None or mb.imap is None:
            raise HTTPException(409, f"mailbox {mb.name!r} needs IMAP and SMTP for drafts")
        return mb

    def drafts_folder(mb: MailboxConfig) -> str:
        folder = special(mb, "drafts")
        if folder is None:
            raise HTTPException(409, f"{address(mb)} has no Drafts folder")
        return folder

    def addr_text(value: str | None) -> list[str]:
        return [f"{n} <{a}>" if n else a for n, a in getaddresses([value or ""]) if a and "@" in a]

    @router.get("/drafts")
    def drafts(who: Principal = Depends(person)) -> dict[str, Any]:
        if not who.has("send"):
            raise HTTPException(403, "this sign-in may not write mail")
        targets = [m for m in who.visible(cfg) if m.imap is not None and m.smtp is not None]

        def one(mb: MailboxConfig) -> tuple[MailboxConfig, list[dict[str, Any]], str | None]:
            try:
                folder = special(mb, "drafts")
                if folder is None:
                    return mb, [], None
                return mb, list_messages(imap_of(mb), folder=folder, limit=50), None
            except (ImapError, OSError) as e:
                return mb, [], str(e)

        rows, errors = [], []
        with ThreadPoolExecutor(max_workers=max(1, len(targets))) as ex:
            for mb, msgs, err in ex.map(one, targets):
                if err:
                    errors.append({"mailbox": mb.name, "error": err})
                for m in msgs:
                    try:
                        ts = parsedate_to_datetime(m.get("date") or "").timestamp()
                    except (TypeError, ValueError):
                        ts = 0
                    rows.append(
                        {
                            "uid": m.get("uid"),
                            "mailbox": mb.name,
                            "mailbox_address": address(mb),
                            "to": ", ".join(addr_text(m.get("to"))),
                            "subject": m.get("subject") or "",
                            "ts": ts,
                        }
                    )
        rows.sort(key=lambda r: r["ts"], reverse=True)
        return {"drafts": rows, "errors": errors}

    @router.get("/drafts/{name}/{uid}")
    def get_draft(name: str, uid: str, who: Principal = Depends(person)) -> dict[str, Any]:
        mb = composer(who, name)
        folder = drafts_folder(mb)
        try:
            msg = imap_fetch(imap_of(mb), uid, folder=folder, reader=True)
        except ImapError as e:
            raise HTTPException(404, str(e)) from e
        return {
            "mailbox": mb.name,
            "uid": uid,
            "folder": folder,
            "from": msg.get("from") or "",
            "to": ", ".join(addr_text(msg.get("to"))),
            "cc": ", ".join(addr_text(msg.get("cc"))),
            "bcc": ", ".join(addr_text(msg.get("bcc"))),
            "subject": msg.get("subject") or "",
            "body": msg.get("body_text") or msg.get("body_reader") or "",
            "in_reply_to": msg.get("in_reply_to") or None,
            "references": msg.get("references") or None,
            "attachments": msg.get("attachments") or [],
        }

    @router.put("/drafts")
    def save_draft(body: dict = Body(...), who: Principal = Depends(person)) -> dict[str, Any]:
        mb = composer(who, str(body.get("mailbox") or ""))
        folder = drafts_folder(mb)
        try:
            check_sender(mb.smtp, body.get("from_address"))  # type: ignore[arg-type]
        except Forbidden as e:
            raise HTTPException(403, str(e)) from e
        attachments = resolve_attachments(who, body.get("attachments"))
        bcc = addrs(body, "bcc")
        try:
            msg = build_message(
                body.get("from_address") or mb.smtp.from_address,  # type: ignore[union-attr]
                addrs(body, "to"),
                str(body.get("subject") or ""),
                body_text=str(body.get("body_text") or ""),
                cc=addrs(body, "cc"),
                in_reply_to=body.get("in_reply_to") or None,
                references=body.get("references") or None,
                attachments=attachments,
            )
            if bcc:
                msg["Bcc"] = ", ".join(bcc)
        except (SmtpError, ValueError) as e:
            raise HTTPException(422, str(e)) from e
        try:
            uid = append_message(imap_of(mb), folder, msg.as_bytes(), flags=r"(\Seen \Draft)")
            if uid is None:
                found = list_messages(
                    imap_of(mb),
                    folder=folder,
                    limit=1,
                    search=f'HEADER Message-ID "{msg["Message-ID"]}"',
                )
                uid = found[0]["uid"] if found else None
        except ImapError as e:
            raise HTTPException(502, str(e)) from e
        result: dict[str, Any] = {
            "mailbox": mb.name,
            "folder": folder,
            "uid": uid,
            "attachments": [
                {"index": i, "filename": a[0], "content_type": a[1], "size": len(a[2])}
                for i, a in enumerate(attachments)
            ],
        }
        replace = body.get("replace")
        if isinstance(replace, dict) and replace.get("uid"):
            try:
                old = composer(who, str(replace.get("mailbox") or ""))
                delete_draft(imap_of(old), str(replace["uid"]), drafts_folder(old))
            except (HTTPException, ImapError) as e:
                log.warning("draft: old version not removed: %s", getattr(e, "detail", e))
                result["replace_error"] = str(getattr(e, "detail", e))
        return result

    @router.delete("/drafts/{name}/{uid}")
    def discard_draft(name: str, uid: str, who: Principal = Depends(person)) -> dict:
        mb = composer(who, name)
        try:
            delete_draft(imap_of(mb), uid, drafts_folder(mb))
        except ImapError as e:
            raise HTTPException(409, str(e)) from e
        return {"ok": True}

    # ── agents ────────────────────────────────────────────────────────────

    @router.get("/activity")
    def activity(
        kind: str | None = Query(None, pattern="^(all|sent|denied)$"),
        limit: int = Query(100, ge=1, le=500),
        who: Principal = Depends(person),
    ) -> dict[str, Any]:
        rows = store.agent_activity(None if kind in (None, "all") else kind, limit)
        addresses = {m.name: address(m) for m in cfg.mailboxes}
        out = []
        for r in rows:
            extra = json.loads(r["fields"] or "{}")
            out.append(
                {
                    "ts": r["ts"],
                    "agent": r["agent"],
                    "action": r["action"],
                    "outcome": r["outcome"],
                    "mailbox": addresses.get(r["mailbox"] or "", r["mailbox"]),
                    "mailbox_name": r["mailbox"],
                    "uid": r["uid"],
                    "to": extra.get("to"),
                    "reason": extra.get("reason"),
                    "moved_to": extra.get("moved_to"),
                    "mailboxes": extra.get("mailboxes"),
                }
            )
        return {"events": out}

    from .agents_api import build_agents_router

    router.include_router(
        build_agents_router(
            cfg,
            store,
            person,
            address,
            approvals,
            managed.token_dates if managed is not None else None,
        )
    )

    from .log_api import build_log_router

    router.include_router(
        build_log_router(cfg, store, person, address, lambda mb: special(mb, "sent"))
    )

    # ── notifications ─────────────────────────────────────────────────────

    def notify_prefs(who: Principal) -> dict[str, Any]:
        saved = store.get_pref("notify", {})
        names = [m.name for m in who.visible(cfg) if m.imap is not None]
        signatures = store.get_pref("signatures", {})
        senders = [m.name for m in who.visible(cfg) if m.smtp is not None]
        return {
            "notify": {n: bool(saved.get(n, True)) for n in names},
            "notify_agent_send": bool(store.get_pref("notify_agent_send", True)),
            "threads": bool(store.get_pref("threads", True)),
            "signatures": {n: str(signatures.get(n, "")) for n in senders},
            # Remote images in HTML mail: always, or only from these sender domains.
            "images": bool(store.get_pref("images", False)),
            "image_senders": list(store.get_pref("image_senders", [])),
            # "" follows the browser; ui_lang is what the browser last resolved
            # to, so pushes sent while no page is open use the same language.
            "lang": str(store.get_pref("lang", "")),
            "ui_lang": str(store.get_pref("ui_lang", "")),
        }

    @router.get("/prefs")
    def get_prefs(who: Principal = Depends(person)) -> dict[str, Any]:
        return notify_prefs(who)

    @router.put("/prefs")
    def put_prefs(body: dict = Body(...), who: Principal = Depends(person)) -> dict[str, Any]:
        current = notify_prefs(who)
        if isinstance(body.get("notify"), dict):
            merged = {
                **current["notify"],
                **{k: bool(v) for k, v in body["notify"].items() if k in current["notify"]},
            }
            store.set_pref("notify", merged)
        if "notify_agent_send" in body:
            store.set_pref("notify_agent_send", bool(body["notify_agent_send"]))
        if "threads" in body:
            store.set_pref("threads", bool(body["threads"]))
        if isinstance(body.get("signatures"), dict):
            merged = {
                **current["signatures"],
                **{
                    k: str(v or "")[:MAX_SIGNATURE]
                    for k, v in body["signatures"].items()
                    if k in current["signatures"]
                },
            }
            store.set_pref("signatures", merged)
        for key in ("lang", "ui_lang"):
            if key in body:
                value = str(body[key] or "")
                if value and value not in i18n.LANGUAGES:
                    raise HTTPException(422, f"unknown language {value!r}")
                store.set_pref(key, value)
        if "images" in body:
            store.set_pref("images", bool(body["images"]))
        if isinstance(body.get("image_senders"), list):
            domains = [str(d).strip().lower()[:253] for d in body["image_senders"]]
            store.set_pref("image_senders", sorted({d for d in domains if d})[:500])
        return notify_prefs(who)

    @router.get("/push/key")
    def push_key(who: Principal = Depends(person)) -> dict[str, str]:
        return {"key": pusher.public_key()}

    @router.post("/push/subscribe")
    def push_subscribe(
        request: Request, body: dict = Body(...), who: Principal = Depends(person)
    ) -> dict:
        keys = body.get("keys") or {}
        endpoint = str(body.get("endpoint") or "")
        if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
            raise HTTPException(422, "invalid push subscription")
        store.add_push(
            endpoint, str(keys["p256dh"]), str(keys["auth"]), request.headers.get("user-agent")
        )
        return {"ok": True}

    @router.post("/push/unsubscribe")
    def push_unsubscribe(body: dict = Body(...), who: Principal = Depends(person)) -> dict:
        store.remove_push(str(body.get("endpoint") or ""))
        return {"ok": True}

    @router.post("/push/test")
    def push_test(who: Principal = Depends(person)) -> dict:
        sent = pusher.send_all(
            {
                "title": "mailgrant",
                "body": i18n.text(i18n.language(store), "push_works"),
                "tag": "test",
                "url": "/app/#/settings",
            }
        )
        return {"sent": sent}

    # ── agent mail waiting for approval ───────────────────────────────────

    if approvals is not None:

        @router.get("/approvals")
        def approval_list(
            status: str = Query("pending", pattern="^(pending|all)$"),
            who: Principal = Depends(person),
        ) -> dict[str, Any]:
            return {"approvals": approvals.for_person(who, status)}

        @router.get("/approvals/{pid}")
        def approval(pid: str, who: Principal = Depends(person)) -> dict[str, Any]:
            found = approvals.detail(who, pid)
            if found is None:
                raise HTTPException(404, "unknown pending send")
            return found

        @router.get("/approvals/{pid}/html")
        def approval_html(pid: str, who: Principal = Depends(person)) -> Response:
            """The HTML body, as its own sandboxed document like any mail (no remote images)."""
            html = approvals.html(who, pid)
            if html is None:
                raise HTTPException(404, "no HTML body")
            return Response(
                html_view.document(html, images=False),
                media_type="text/html; charset=utf-8",
                headers={
                    "content-security-policy": html_view.policy(False),
                    "x-frame-options": "SAMEORIGIN",
                },
            )

        def decide(fn: Any, pid: str, who: Principal, *args: Any) -> dict[str, Any]:
            try:
                found = fn(who, pid, *args)
            except Conflict as e:
                raise HTTPException(409, f"already {e}") from e
            except Forbidden as e:
                # Approving sends: like Compose, it needs the send scope.
                audit.record(who.name, "approve_send", "denied", pending_id=pid, reason="scope")
                raise HTTPException(403, str(e)) from e
            if found is None:
                raise HTTPException(404, "unknown pending send")
            return found

        @router.post("/approvals/{pid}/approve")
        def approve(pid: str, who: Principal = Depends(person)) -> dict[str, Any]:
            return decide(approvals.approve, pid, who)

        @router.post("/approvals/{pid}/reject")
        def reject(pid: str, body: dict = Body({}), who: Principal = Depends(person)) -> dict:
            return decide(approvals.reject, pid, who, str(body.get("note") or ""))

    if managed is not None:
        from .admin import build_admin_router

        managed.on_change.append(special_cache.clear)
        router.include_router(build_admin_router(cfg, managed, person, confirmed, approvals))

    return router


def agent_send_notifier(cfg: Config, store: Store, pusher: Pusher):
    """Audit sink: store every entry, and push when an agent sends mail."""
    assert cfg.web is not None
    person_name = cfg.web.user.name

    def address(name: str) -> str:
        # Looked up on each send: with `manage`, mailboxes come and go while
        # the server runs.
        mb = cfg.get(name)
        if mb is None:
            return name
        return mb.imap.username if mb.imap else mb.smtp.username if mb.smtp else mb.name

    def sink(entry: dict[str, Any]) -> None:
        if entry.pop("via_web", False) and entry["action"].startswith("passkey"):
            return  # account events stay in the log, not in the agents' history
        via = "person" if entry["agent"] == person_name else "agent"
        store.add_audit(entry, via)
        if (
            via == "agent"
            and entry["action"] == "send"
            and entry["outcome"] == "ok"
            # The person approved this one a moment ago.
            and not entry.get("approved_by")
            and store.get_pref("notify_agent_send", True)
        ):
            lang = i18n.language(store)
            payload = {
                "title": i18n.text(lang, "agent_sent", agent=entry["agent"]),
                "body": i18n.text(
                    lang,
                    "agent_sent_body",
                    mailbox=address(entry.get("mailbox") or ""),
                    to=", ".join(entry.get("to") or []),
                ),
                "tag": f"agent-send:{entry.get('message_id')}",
                "url": "/app/#/agents",
            }
            threading.Thread(target=pusher.send_all, args=(payload,), daemon=True).start()

    return sink
