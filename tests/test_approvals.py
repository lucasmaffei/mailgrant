"""Send approval: an agent's mail waits for the person, over REST and MCP."""

from __future__ import annotations

import email
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from test_smtp_integration import smtp_sink  # noqa: F401 - fixture

from mailgrant import approvals, audit
from mailgrant.config import load_config
from mailgrant.server import create_app

ORIGIN = "https://mail.example.org"
H = {"X-Mailgrant": "1", "Origin": ORIGIN}
BOT = "EXAMPLE-bot-token"  # sends with approval
PLAIN = "EXAMPLE-plain-token"  # sends at once, as every agent did before
OTHER = "EXAMPLE-other-token"  # another agent with approval
SUBJECT = "Proposta EXAMPLE-SUBJECT-7f3a"
BODY = "Corpo EXAMPLE-BODY-91c2, nada real."
MAIL = {"to": ["client@example.org"], "subject": SUBJECT, "body_text": BODY}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def write_config(tmp_path: Path, host: str, port: int) -> str:
    # The capture sink speaks no AUTH: an empty username skips the login. The
    # IMAP part is never dialled; it gives the mailbox its address.
    smtp = f'{{host: {host}, port: {port}, tls: none, username: "", password: "",'
    smtp += " from_address: alpha@example.org}"
    body = f"""
agents:
  - {{name: bot, token: "{BOT}", mailboxes: ["*"], scopes: [read, send], send_approval: true}}
  - {{name: plain, token: "{PLAIN}", mailboxes: ["*"], scopes: [read, send]}}
  - {{name: other, token: "{OTHER}", mailboxes: ["*"], scopes: [send], send_approval: true}}
mailboxes:
  - name: alpha
    imap: {{host: mail.invalid, username: alpha@example.org, password: x}}
    smtp: {smtp}
web:
  origin: {ORIGIN}
  data_dir: {tmp_path / "data"}
  poll_seconds: 3600
  manage: true
  user: {{name: lucas}}
"""
    p = tmp_path / "config.yaml"
    p.write_text(body)
    return str(p)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, smtp_sink):  # noqa: F811
    sink, host, port = smtp_sink
    monkeypatch.setenv("MAILGRANT_SECRET_KEY", "test-key-for-mailgrant")
    monkeypatch.setattr("mailgrant.web.watcher.Watcher.start", lambda self: False)
    pushes: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "mailgrant.web.push.Pusher.send_all", lambda self, payload: pushes.append(payload) or 1
    )
    cfg = load_config(write_config(tmp_path, host, port))
    with TestClient(create_app(cfg), base_url=ORIGIN) as client:
        sign_in(client, monkeypatch)
        yield SimpleNamespace(
            client=client,
            sink=sink,
            pushes=pushes,
            cfg=cfg,
            store=client.app.state.web_store,  # type: ignore[attr-defined]
            queue=client.app.state.web_approvals,  # type: ignore[attr-defined]
            data=tmp_path / "data",
        )
    audit.clear_sinks()


def sign_in(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta

    store = client.app.state.web_store  # type: ignore[attr-defined]
    monkeypatch.setattr(
        "mailgrant.web.api.verify_registration_response",
        Mock(
            return_value=SimpleNamespace(
                credential_id=b"cred-1", credential_public_key=b"pk", sign_count=0
            )
        ),
    )
    invite = store.create_invite(timedelta(minutes=5))
    opts = client.post("/app/api/auth/register/options", headers=H, json={"invite": invite})
    client.post(
        "/app/api/auth/register/verify",
        headers=H,
        json={"challenge_id": opts.json()["challenge_id"], "name": "x", "credential": {}},
    )
    store.confirm_session(client.cookies.get("mg_session"))


def wait_for(cond: Any, seconds: float = 3) -> None:
    end = time.monotonic() + seconds
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        time.sleep(0.02)


def ask(env: SimpleNamespace, token: str = BOT, **extra: Any) -> dict[str, Any]:
    r = env.client.post("/mailboxes/alpha/send", headers=bearer(token), json={**MAIL, **extra})
    assert r.status_code == 202, r.text
    return r.json()


def audit_rows(env: SimpleNamespace) -> list[dict[str, Any]]:
    with env.store._conn() as db:
        return [dict(r) for r in db.execute("SELECT * FROM audit ORDER BY id")]


# ── REST ────────────────────────────────────────────────────────────────────


def test_agents_without_approval_send_at_once(env: SimpleNamespace) -> None:
    r = env.client.post("/mailboxes/alpha/send", headers=bearer(PLAIN), json=MAIL)
    assert r.status_code == 200 and r.json()["message_id"]
    assert len(env.sink.messages) == 1
    assert env.client.get("/whoami", headers=bearer(PLAIN)).json()["send_approval"] is False


def test_approval_agent_gets_202_and_nothing_leaves(env: SimpleNamespace) -> None:
    assert env.client.get("/whoami", headers=bearer(BOT)).json()["send_approval"] is True
    out = ask(env)
    assert out["status"] == "pending_approval" and out["pending_id"].startswith("ps_")
    assert out["status_url"] == f"/sends/{out['pending_id']}" and out["expires_at"]
    assert env.sink.messages == []
    wait_for(lambda: env.pushes)
    push = env.pushes[0]
    assert push["title"] == "bot wants to send an email"
    assert SUBJECT in push["body"] and "client@example.org" in push["body"]
    assert push["url"] == f"/app/#/approvals/{out['pending_id']}"
    status = env.client.get(out["status_url"], headers=bearer(BOT)).json()
    assert status["status"] == "pending_approval"
    mine = env.client.get("/sends", headers=bearer(BOT)).json()["sends"]
    assert [s["pending_id"] for s in mine] == [out["pending_id"]]


def test_approve_sends_and_the_agent_learns_the_message_id(env: SimpleNamespace) -> None:
    pid = ask(env, in_reply_to="<orig@example.org>")["pending_id"]
    counts = env.client.get("/app/api/counts").json()
    assert counts["pending_approvals"] == 1
    seen = env.client.get(f"/app/api/approvals/{pid}").json()
    assert seen["subject"] == SUBJECT and seen["body_text"] == BODY and seen["agent"] == "bot"
    done = env.client.post(f"/app/api/approvals/{pid}/approve", headers=H)
    assert done.status_code == 200 and done.json()["status"] == "sent"
    assert len(env.sink.messages) == 1
    sent = email.message_from_bytes(env.sink.messages[0])
    assert sent["Subject"] == SUBJECT and sent["In-Reply-To"] == "<orig@example.org>"
    status = env.client.get(f"/sends/{pid}", headers=bearer(BOT)).json()
    assert status["status"] == "sent" and status["message_id"] == sent["Message-ID"]
    # A second tap changes nothing.
    assert env.client.post(f"/app/api/approvals/{pid}/approve", headers=H).status_code == 409
    assert len(env.sink.messages) == 1
    rows = [(r["agent"], r["action"], r["outcome"]) for r in audit_rows(env)]
    assert ("bot", "send", "pending") in rows and ("lucas", "approve_send", "ok") in rows
    ok = next(r for r in audit_rows(env) if r["action"] == "send" and r["outcome"] == "ok")
    assert ok["agent"] == "bot" and ok["via"] == "agent" and ok["message_id"] == sent["Message-ID"]
    assert json.loads(ok["fields"])["approved_by"] == "lucas"
    # The person just approved it: no "bot sent an email" push on top.
    time.sleep(0.1)
    assert not [p for p in env.pushes if p["title"] == "bot sent an email"]


def test_reject_reaches_the_agent_with_the_note(env: SimpleNamespace) -> None:
    pid = ask(env)["pending_id"]
    r = env.client.post(
        f"/app/api/approvals/{pid}/reject", headers=H, json={"note": "Tom errado, refaça."}
    )
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    status = env.client.get(f"/sends/{pid}", headers=bearer(BOT)).json()
    assert status == {**status, "status": "rejected", "reason": "Tom errado, refaça."}
    assert env.sink.messages == []
    assert env.client.post(f"/app/api/approvals/{pid}/approve", headers=H).status_code == 409
    rejected = [r for r in audit_rows(env) if r["action"] == "reject_send"]
    assert json.loads(rejected[0]["fields"]) == {"target": "bot", "pending_id": pid, "note": True}


def test_another_agent_cannot_see_the_send(env: SimpleNamespace) -> None:
    pid = ask(env)["pending_id"]
    assert env.client.get(f"/sends/{pid}", headers=bearer(OTHER)).status_code == 404
    assert env.client.get(f"/sends/{pid}", headers=bearer(PLAIN)).status_code == 404
    assert env.client.get("/sends/ps_nope", headers=bearer(BOT)).status_code == 404
    assert env.client.get(f"/sends/{pid}").status_code == 401


def test_wait_returns_as_soon_as_it_is_decided(env: SimpleNamespace) -> None:
    pid = ask(env)["pending_id"]
    timer = threading.Timer(
        1.0, lambda: env.client.post(f"/app/api/approvals/{pid}/approve", headers=H)
    )
    timer.start()
    started = time.monotonic()
    status = env.client.get(f"/sends/{pid}?wait=10", headers=bearer(BOT)).json()
    timer.join()
    assert status["status"] == "sent" and time.monotonic() - started < 5
    assert env.client.get(f"/sends/{pid}?wait=31", headers=bearer(BOT)).status_code == 422


def test_an_old_send_expires(env: SimpleNamespace) -> None:
    pid = ask(env)["pending_id"]
    with env.store._conn() as db:
        db.execute("UPDATE pending_sends SET expires_at = '2000-01-01T00:00:00+00:00'")
    assert env.client.get(f"/sends/{pid}", headers=bearer(BOT)).json()["status"] == "expired"
    assert env.client.post(f"/app/api/approvals/{pid}/approve", headers=H).status_code == 409
    assert env.sink.messages == []
    assert [r["outcome"] for r in audit_rows(env) if r["action"] == "send"] == [
        "pending",
        "expired",
    ]


def test_two_approvals_at_once_send_once(env: SimpleNamespace) -> None:
    pid = ask(env)["pending_id"]
    codes: list[int] = []

    def tap() -> None:
        codes.append(env.client.post(f"/app/api/approvals/{pid}/approve", headers=H).status_code)

    taps = [threading.Thread(target=tap) for _ in range(4)]
    for t in taps:
        t.start()
    for t in taps:
        t.join()
    assert sorted(codes) == [200, 409, 409, 409]
    assert len(env.sink.messages) == 1


def test_a_grant_taken_away_before_approval_is_not_used(env: SimpleNamespace) -> None:
    pid = ask(env)["pending_id"]
    r = env.client.put(
        "/app/api/admin/agents/bot", headers=H, json={"mailboxes": ["*"], "scopes": ["read"]}
    )
    assert r.status_code == 200, r.text
    done = env.client.post(f"/app/api/approvals/{pid}/approve", headers=H).json()
    assert done["status"] == "rejected" and done["reason"] == "grant_changed"
    assert env.sink.messages == []


def test_revoking_the_agent_rejects_what_it_left_waiting(env: SimpleNamespace) -> None:
    pid = ask(env)["pending_id"]
    assert env.client.post("/app/api/admin/agents/bot/revoke", headers=H).status_code == 200
    assert env.store.pending(pid)["status"] == "rejected"
    assert env.client.get("/whoami", headers=bearer(BOT)).status_code == 401


def test_without_a_queue_the_mail_is_refused_never_sent(env: SimpleNamespace) -> None:
    approvals.unregister()
    r = env.client.post("/mailboxes/alpha/send", headers=bearer(BOT), json=MAIL)
    assert r.status_code == 503
    assert env.sink.messages == []
    assert env.client.get("/sends", headers=bearer(BOT)).json() == {"sends": []}


def test_an_agent_cannot_fill_the_queue(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mailgrant.web.approvals.MAX_OPEN", 2)
    ask(env)
    ask(env)
    r = env.client.post("/mailboxes/alpha/send", headers=bearer(BOT), json=MAIL)
    assert r.status_code == 429
    # Another agent has its own room.
    ask(env, token=OTHER)


def test_no_subject_or_body_survives_a_decision(env: SimpleNamespace) -> None:
    sent = ask(env)["pending_id"]
    dropped = ask(env)["pending_id"]
    pending = ask(env)["pending_id"]
    env.client.post(f"/app/api/approvals/{sent}/approve", headers=H)
    env.client.post(f"/app/api/approvals/{dropped}/reject", headers=H, json={})
    with env.store._conn() as db:
        rows = {r["id"]: r for r in db.execute("SELECT * FROM pending_sends")}
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert rows[sent]["payload"] is None and rows[dropped]["payload"] is None
    assert rows[pending]["payload"] is not None
    # Not in the audit history, and not in any file of the data dir in clear.
    for row in audit_rows(env):
        assert SUBJECT not in json.dumps(row) and BODY not in json.dumps(row)
    for f in env.data.iterdir():
        raw = f.read_bytes()
        assert SUBJECT.encode() not in raw and BODY.encode() not in raw, f.name


# ── MCP ─────────────────────────────────────────────────────────────────────


def mcp(env: SimpleNamespace, token: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
    r = env.client.post(
        "/mcp",
        headers={**bearer(token), "accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    assert r.status_code == 200, r.text
    text = r.text.strip()
    if not text.startswith("{"):
        text = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")][-1]
    return json.loads(text)["result"]


def call(env: SimpleNamespace, token: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    result = mcp(env, token, "tools/call", {"name": tool, "arguments": args})
    return json.loads(result["content"][0]["text"])


def test_mcp_tools_only_change_for_approval_agents(env: SimpleNamespace) -> None:
    plain = {t["name"]: t for t in mcp(env, PLAIN, "tools/list", {})["tools"]}
    bot = {t["name"]: t for t in mcp(env, BOT, "tools/list", {})["tools"]}
    assert "send_status" not in plain and "send_status" in bot
    assert "NOT sent at once" in bot["send"]["description"]
    assert "NOT sent" not in plain["send"]["description"]
    assert call(env, BOT, "whoami", {})["send_approval"] is True


def test_mcp_send_waits_and_send_status_follows_it(env: SimpleNamespace) -> None:
    out = call(env, BOT, "send", {"mailbox": "alpha", **MAIL})
    assert out["status"] == "pending_approval" and "send_status" in out["next"]
    pid = out["pending_id"]
    assert env.sink.messages == []
    assert call(env, BOT, "send_status", {"pending_id": pid})["status"] == "pending_approval"
    env.client.post(f"/app/api/approvals/{pid}/reject", headers=H, json={"note": "não"})
    assert call(env, BOT, "send_status", {"pending_id": pid}) == {
        **call(env, BOT, "send_status", {"pending_id": pid}),
        "status": "rejected",
        "reason": "não",
    }
    assert "error" in call(env, OTHER, "send_status", {"pending_id": pid})
    # A plain agent's MCP send is unchanged.
    assert call(env, PLAIN, "send", {"mailbox": "alpha", **MAIL})["message_id"]
    assert len(env.sink.messages) == 1


# ── the "agent sent" push (bug found on the way) ───────────────────────────


def test_agent_send_push_names_a_mailbox_added_while_running(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, port = env.cfg.get("alpha").smtp.host, env.cfg.get("alpha").smtp.port
    r = env.client.post(
        "/app/api/admin/mailboxes",
        headers=H,
        json={
            "name": "beta",
            "imap": {"host": "mail.invalid", "username": "beta@example.org", "password": "x"},
            "smtp": {
                "host": host,
                "port": port,
                "tls": "none",
                "username": "",
                "password": "unused",
                "from_address": "beta@example.org",
            },
        },
    )
    assert r.status_code == 200, r.text
    assert (
        env.client.post("/mailboxes/beta/send", headers=bearer(PLAIN), json=MAIL).status_code == 200
    )
    wait_for(lambda: any(p["title"] == "plain sent an email" for p in env.pushes))
    push = next(p for p in env.pushes if p["title"] == "plain sent an email")
    # Before the fix the address map was built at start and this said "From  to …".
    assert push["body"] == "From beta@example.org to client@example.org"
