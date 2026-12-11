"""Send approval, second round: each finding of the review has a test that fails
without its fix, and each check the mutation run found untested has one too."""

from __future__ import annotations

import hashlib
import json
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio.to_thread
import pytest
from fastapi.testclient import TestClient
from test_approvals import (  # noqa: F401 - env is a fixture
    BOT,
    MAIL,
    ORIGIN,
    OTHER,
    PLAIN,
    H,
    ask,
    audit_rows,
    bearer,
    call,
    env,
    mcp,
    wait_for,
)
from test_smtp_integration import smtp_sink  # noqa: F401 - fixture

from mailgrant import approvals, audit
from mailgrant.config import ConfigError, load_config
from mailgrant.grants import Principal, authenticate
from mailgrant.imap_client import ImapError, append_message
from mailgrant.server import create_app
from mailgrant.web import approvals as web_approvals

# Fixtures of test_approvals and test_smtp_integration, used here by name.
FIXTURES = (env, smtp_sink)


def rows(env: SimpleNamespace) -> list[dict[str, Any]]:
    with env.store._conn() as db:
        return [dict(r) for r in db.execute("SELECT * FROM pending_sends ORDER BY created_at")]


def managed_row(env: SimpleNamespace, name: str) -> dict[str, Any]:
    with env.store._conn() as db:
        raw = db.execute("SELECT data FROM managed_agents WHERE name = ?", (name,)).fetchone()
    return json.loads(raw["data"])


def unconfirm(env: SimpleNamespace) -> None:
    with env.store._conn() as db:
        db.execute("UPDATE sessions SET confirmed_at = NULL")


def sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ── 1. a wait holds no thread, and an agent holds few waits ─────────────────


def test_waits_hold_no_thread_and_are_capped_per_agent(env: SimpleNamespace) -> None:
    """Review item 1. With room for only 4 threads, 4 waits used to take them all
    and stall every other agent's call until they ended."""

    async def few_threads() -> None:
        anyio.to_thread.current_default_thread_limiter().total_tokens = 4

    env.client.portal.call(few_threads)
    mine = [ask(env)["pending_id"], ask(env)["pending_id"]]
    theirs = [ask(env, token=OTHER)["pending_id"], ask(env, token=OTHER)["pending_id"]]
    done: list[float] = []

    def rest(token: str, pid: str) -> None:
        env.client.get(f"/sends/{pid}?wait=4", headers=bearer(token))
        done.append(time.monotonic())

    def over_mcp(token: str, pid: str) -> None:
        call(env, token, "send_status", {"pending_id": pid, "wait": 4})
        done.append(time.monotonic())

    waits = [
        threading.Thread(target=rest, args=(BOT, mine[0])),
        threading.Thread(target=over_mcp, args=(BOT, mine[1])),
        threading.Thread(target=rest, args=(OTHER, theirs[0])),
        threading.Thread(target=over_mcp, args=(OTHER, theirs[1])),
    ]
    started = time.monotonic()
    for w in waits:
        w.start()
    time.sleep(0.5)
    # Another agent's call answers while the four wait.
    r = env.client.get("/whoami", headers=bearer(PLAIN))
    assert r.status_code == 200 and time.monotonic() - started < 2.5
    # A third wait of the same agent gets the state at once instead of waiting.
    t0 = time.monotonic()
    third = env.client.get(f"/sends/{mine[0]}?wait=4", headers=bearer(BOT)).json()
    assert third["status"] == "pending_approval" and time.monotonic() - t0 < 1.5
    for w in waits:
        w.join()
    assert len(done) == 4 and min(done) - started >= 3.5, "each one did wait"
    # The slots are given back: the agent may wait again.
    assert env.queue._waits == {}


# ── 2. an older version refuses the token of an agent with approval ─────────


def old_version_accepts(env: SimpleNamespace, token: str) -> bool:
    """What v0.12.1 does with the row: it knows only token / token_sha256."""
    row = managed_row(env, "bot")
    return row.get("token") == token or row.get("token_sha256") == sha(token)


def test_an_older_version_refuses_an_approval_agents_token(env: SimpleNamespace) -> None:
    """Review item 2: going back to v0.12.1 must not turn approval into sending."""
    row = managed_row(env, "bot")
    assert row["approval_token_sha256"] == sha(BOT) and row["token_sha256"] != sha(BOT)
    assert not old_version_accepts(env, BOT)
    # This version still knows the agent and still queues its mail.
    assert authenticate(env.cfg, BOT).approval is True  # type: ignore[union-attr]
    ask(env)
    # Switched off, the real hash is where every version reads it.
    r = env.client.put(
        "/app/api/admin/agents/bot",
        headers=H,
        json={"mailboxes": ["*"], "scopes": ["read", "send"], "send_approval": False},
    )
    assert r.status_code == 200, r.text
    row = managed_row(env, "bot")
    assert row["token_sha256"] == sha(BOT) and "approval_token_sha256" not in row
    assert old_version_accepts(env, BOT)
    # On again, and with a new token: hidden again each time.
    env.client.put(
        "/app/api/admin/agents/bot",
        headers=H,
        json={"mailboxes": ["*"], "scopes": ["read", "send"], "send_approval": True},
    )
    assert not old_version_accepts(env, BOT)
    token = env.client.post("/app/api/admin/agents/bot/token", headers=H).json()["token"]
    assert not old_version_accepts(env, token)
    assert authenticate(env.cfg, token).approval is True  # type: ignore[union-attr]
    assert managed_row(env, "bot")["approval_token_sha256"] == sha(token)


# ── 3. approving needs the send scope ───────────────────────────────────────


def test_a_person_who_cannot_send_cannot_approve(env: SimpleNamespace) -> None:
    """Review item 3: approving sends the mail, so it needs what Compose needs."""
    pid = ask(env)["pending_id"]
    env.cfg.web.user.scopes = ["read"]
    r = env.client.post(f"/app/api/approvals/{pid}/approve", headers=H)
    assert r.status_code == 403
    assert env.sink.messages == [] and env.store.pending(pid)["status"] == "pending"
    assert ("lucas", "approve_send", "denied") in [
        (a["agent"], a["action"], a["outcome"]) for a in audit_rows(env)
    ]
    # Refusing sends nothing: still allowed.
    r = env.client.post(f"/app/api/approvals/{pid}/reject", headers=H, json={})
    assert r.status_code == 200 and r.json()["status"] == "rejected"


# ── 5. a namesake made later is another agent ───────────────────────────────


def test_an_agent_made_again_does_not_inherit_the_old_sends(env: SimpleNamespace) -> None:
    """Review item 5."""
    pid = ask(env)["pending_id"]
    assert (
        env.client.post(f"/app/api/approvals/{pid}/approve", headers=H).json()["status"] == "sent"
    )
    assert env.client.delete("/app/api/admin/agents/bot", headers=H).status_code == 200
    r = env.client.post(
        "/app/api/admin/agents",
        headers=H,
        json={"name": "bot", "mailboxes": ["*"], "scopes": ["send"], "send_approval": True},
    )
    token = r.json()["token"]
    assert env.client.get("/sends?status=all", headers=bearer(token)).json() == {"sends": []}
    assert env.client.get(f"/sends/{pid}", headers=bearer(token)).status_code == 404
    assert "error" in call(env, token, "send_status", {"pending_id": pid})


def test_edits_and_new_tokens_keep_the_agents_sends(env: SimpleNamespace) -> None:
    """The id that tells namesakes apart doesn't change for the same agent."""
    pid = ask(env)["pending_id"]
    uid = managed_row(env, "bot")["uid"]
    assert uid and rows(env)[0]["agent_uid"] == uid
    env.client.put(
        "/app/api/admin/agents/bot",
        headers=H,
        json={"description": "x", "mailboxes": ["*"], "scopes": ["read", "send"]},
    )
    token = env.client.post("/app/api/admin/agents/bot/token", headers=H).json()["token"]
    assert managed_row(env, "bot")["uid"] == uid
    assert env.client.get(f"/sends/{pid}", headers=bearer(token)).status_code == 200
    done = env.client.post(f"/app/api/approvals/{pid}/approve", headers=H).json()
    assert done["status"] == "sent"


def test_agents_saved_before_ids_keep_their_sends(env: SimpleNamespace) -> None:
    """A row from before ids existed has none, and keeps none when edited."""
    row = managed_row(env, "bot")
    row.pop("uid")
    env.store.managed_write(put={"agents": {"bot": row}})
    env.cfg._refresh.__self__.load(force=True)  # the Managed that loads the rows
    pid = ask(env)["pending_id"]
    env.client.put(
        "/app/api/admin/agents/bot",
        headers=H,
        json={"description": "y", "mailboxes": ["*"], "scopes": ["read", "send"]},
    )
    assert managed_row(env, "bot")["uid"] == ""
    assert env.client.get(f"/sends/{pid}", headers=bearer(BOT)).status_code == 200


# ── 6. what the send would refuse is refused before it waits ────────────────


@pytest.mark.parametrize(
    "bad",
    [
        {"to": ["not-an-address"]},
        {"to": ["client@example.org"], "cc": ["@example.org"]},
        {"subject": "x\r\nBcc: someone@example.org"},
        {"reply_to": "a@example.org\r\nX-Evil: 1"},
        {"in_reply_to": "<a@b>\r\nX-Evil: 1"},
    ],
)
def test_bad_input_is_refused_before_it_waits(env: SimpleNamespace, bad: dict) -> None:
    """Review item 6: a 422 now, not a 202 that fails after the person approved."""
    r = env.client.post("/mailboxes/alpha/send", headers=bearer(BOT), json={**MAIL, **bad})
    assert r.status_code == 422, r.text
    assert "error" in call(env, BOT, "send", {"mailbox": "alpha", **MAIL, **bad})
    assert rows(env) == [] and env.pushes == [] and env.sink.messages == []


# ── 7. no push of a subject the person may not see ──────────────────────────


def config_text(tmp_path: Path, agent_boxes: str, user_boxes: str) -> str:
    body = f"""
agents:
  - {{name: bot, token: "{BOT}", mailboxes: {agent_boxes}, scopes: [send], send_approval: true}}
mailboxes:
  - {{name: alpha, smtp: {{host: h, username: a@x.org, password: x, from_address: a@x.org}}}}
  - {{name: beta, smtp: {{host: h, username: b@x.org, password: x, from_address: b@x.org}}}}
web:
  origin: {ORIGIN}
  data_dir: {tmp_path / "data"}
  user: {{name: lucas, mailboxes: {user_boxes}}}
"""
    p = tmp_path / "config.yaml"
    p.write_text(body)
    return str(p)


def test_an_approval_agent_must_send_only_where_the_person_sees(tmp_path: Path) -> None:
    """Review item 7, in the config: who approves must see the mailbox."""
    for agent, user in (('["*"]', "[alpha]"), ("[beta]", "[alpha]"), ("[alpha, beta]", "[beta]")):
        with pytest.raises(ConfigError, match="web user can.t see"):
            load_config(config_text(tmp_path, agent, user))
    for agent, user in (("[alpha]", "[alpha]"), ('["*"]', '["*"]'), ("[beta]", '["*"]')):
        load_config(config_text(tmp_path, agent, user))


def test_no_push_for_a_mailbox_the_person_does_not_see(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review item 7, at the push: kept even if the config check is bypassed."""
    blind = Principal(name="lucas", scopes=frozenset({"read", "send"}), mailboxes=frozenset())
    monkeypatch.setattr(web_approvals, "web_principal", lambda cfg: blind)
    ask(env)
    time.sleep(0.2)
    assert env.pushes == []


# ── 8. no key file for an instance nobody's mail waits on ───────────────────


def test_the_key_is_made_only_when_mail_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, smtp_sink  # noqa: F811
) -> None:
    """Review item 8."""
    _sink, host, port = smtp_sink
    monkeypatch.delenv("MAILGRANT_SECRET_KEY", raising=False)
    monkeypatch.setattr("mailgrant.web.watcher.Watcher.start", lambda self: False)
    monkeypatch.setattr("mailgrant.web.push.Pusher.send_all", lambda self, payload: 1)
    body = f"""
agents:
  - {{name: bot, token: "{BOT}", mailboxes: ["*"], scopes: [send], send_approval: true}}
mailboxes:
  - name: alpha
    smtp: {{host: {host}, port: {port}, tls: none, username: "", password: "",
      from_address: alpha@example.org}}
web:
  origin: {ORIGIN}
  data_dir: {tmp_path / "data"}
  user: {{name: lucas}}
"""
    (tmp_path / "config.yaml").write_text(body)
    cfg = load_config(str(tmp_path / "config.yaml"))
    key = tmp_path / "data" / "secret.key"
    try:
        with TestClient(create_app(cfg), base_url=ORIGIN) as client:
            assert client.get("/whoami", headers=bearer(BOT)).status_code == 200
            assert client.get("/sends", headers=bearer(BOT)).status_code == 200
            assert not key.exists()
            r = client.post("/mailboxes/alpha/send", headers=bearer(BOT), json=MAIL)
            assert r.status_code == 202 and key.exists()
    finally:
        audit.clear_sinks()


# ── plausible findings ──────────────────────────────────────────────────────


def test_to_cc_and_bcc_stay_apart(env: SimpleNamespace) -> None:
    """A Bcc is never shown as a To, to the agent or to the person."""
    out = ask(env, cc=["cc@example.org"], bcc=["hidden@example.org"])
    assert (out["to"], out["cc"], out["bcc"]) == (
        ["client@example.org"],
        ["cc@example.org"],
        ["hidden@example.org"],
    )
    listed = env.client.get("/app/api/approvals").json()["approvals"][0]
    assert listed["to"] == ["client@example.org"] and listed["bcc"] == ["hidden@example.org"]
    wait_for(lambda: env.pushes)
    assert "hidden@example.org" not in env.pushes[0]["body"]
    pid = out["pending_id"]
    env.client.post(f"/app/api/approvals/{pid}/approve", headers=H)
    # Decided, the content is gone but the recipients still say which is which.
    seen = env.client.get(f"/app/api/approvals/{pid}").json()
    assert seen["to"] == ["client@example.org"] and seen["bcc"] == ["hidden@example.org"]
    assert env.client.get(f"/sends/{pid}", headers=bearer(BOT)).json()["bcc"] == [
        "hidden@example.org"
    ]


def test_an_old_form_does_not_switch_approval_off(env: SimpleNamespace) -> None:
    """M28: a save without the field (the settings form now sends it only when
    it changed it) keeps the approval as it is."""
    r = env.client.put(
        "/app/api/admin/agents/bot",
        headers=H,
        json={"description": "edited", "mailboxes": ["*"], "scopes": ["read", "send"]},
    )
    assert r.status_code == 200 and r.json()["agent"]["send_approval"] is True
    assert authenticate(env.cfg, BOT).approval is True  # type: ignore[union-attr]
    assert ask(env)["status"] == "pending_approval"


def test_a_copy_to_sent_that_fails_still_says_sent(env: SimpleNamespace) -> None:
    """The mail left by SMTP: the agent must not read it as failed and send again."""
    env.cfg.get("alpha").smtp.save_copy_to = "Sent"
    pid = ask(env)["pending_id"]
    done = env.client.post(f"/app/api/approvals/{pid}/approve", headers=H).json()
    assert done["status"] == "sent" and done["message_id"] and done["error"]
    status = env.client.get(f"/sends/{pid}", headers=bearer(BOT)).json()
    assert status["status"] == "sent" and status["copy_error"]
    assert len(env.sink.messages) == 1


def test_a_send_cut_after_smtp_is_sent_not_failed(env: SimpleNamespace) -> None:
    """M27 and the stalled APPEND: a send stuck half-way becomes failed, unless
    SMTP had already taken it; then it is sent, and says the copy didn't finish."""
    gone = ask(env)["pending_id"]
    unknown = ask(env)["pending_id"]
    with env.store._conn() as db:
        db.execute(
            "UPDATE pending_sends SET status = 'sending', decided_at = ?, decided_by = 'lucas'",
            ("2000-01-01T00:00:00+00:00",),
        )
        db.execute("UPDATE pending_sends SET message_id = '<m@x>' WHERE id = ?", (gone,))
    first = env.client.get(f"/sends/{gone}", headers=bearer(BOT)).json()
    assert first["status"] == "sent" and first["message_id"] == "<m@x>"
    assert first["copy_error"] == web_approvals.COPY_INTERRUPTED
    second = env.client.get(f"/sends/{unknown}", headers=bearer(BOT)).json()
    assert second["status"] == "failed" and "interrupted" in second["error"]
    assert env.store.pending(unknown)["payload"] is None


def test_smtp_marks_the_send_before_the_copy(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The message id is saved the moment SMTP takes it, before the copy to Sent."""
    seen: list[Any] = []

    def copy(imap: Any, folder: str, raw: bytes, *a: Any, **k: Any) -> None:
        seen.append(env.store.pending(pid)["message_id"])
        raise ImapError("stalled")

    monkeypatch.setattr("mailgrant.smtp_client.append_message", copy)
    env.cfg.get("alpha").smtp.save_copy_to = "Sent"
    pid = ask(env)["pending_id"]
    env.client.post(f"/app/api/approvals/{pid}/approve", headers=H)
    assert seen and seen[0], "the id was there while the copy ran"


def test_append_gives_up_on_a_server_that_never_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before, the copy to Sent had no timeout: a silent server held the send."""
    import imaplib

    from mailgrant.config import ImapConfig

    monkeypatch.setattr("mailgrant.imap_client.APPEND_TIMEOUT", 0.5, raising=False)

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    cfg = ImapConfig(host="127.0.0.1", port=port, tls="none", username="u", password="p")
    errors: list[BaseException] = []

    def run() -> None:
        try:
            append_message(cfg, "Sent", b"x")
        except (ImapError, OSError, imaplib.IMAP4.error) as e:
            errors.append(e)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(5)
    server.close()
    assert not t.is_alive() and errors, "it gave up instead of waiting forever"


# ── checks the mutation run found untested ──────────────────────────────────


def test_m4_m5_a_send_in_a_mailbox_the_person_cannot_see(env: SimpleNamespace) -> None:
    """Listing, detail, HTML, counts, approve and reject all check the mailbox."""
    pid = ask(env, body_html="<p>x</p>")["pending_id"]
    r = env.client.post(
        "/app/api/admin/mailboxes",
        headers=H,
        json={
            "name": "beta",
            "smtp": {
                "host": "h",
                "username": "b@example.org",
                "password": "x",
                "from_address": "b@example.org",
            },
        },
    )
    assert r.status_code == 200, r.text
    env.cfg.web.user.mailboxes = ["beta"]
    assert env.client.get("/app/api/approvals?status=all").json() == {"approvals": []}
    assert env.client.get("/app/api/counts").json()["pending_approvals"] == 0
    assert env.client.get(f"/app/api/approvals/{pid}").status_code == 404
    assert env.client.get(f"/app/api/approvals/{pid}/html").status_code == 404
    assert env.client.post(f"/app/api/approvals/{pid}/approve", headers=H).status_code == 404
    r = env.client.post(f"/app/api/approvals/{pid}/reject", headers=H, json={})
    assert r.status_code == 404
    assert env.sink.messages == [] and env.store.pending(pid)["status"] == "pending"


def test_m6_revoke_toggle_and_rotate_need_the_passkey(env: SimpleNamespace) -> None:
    unconfirm(env)
    calls = [
        ("post", "/app/api/admin/agents/bot/revoke", None),
        (
            "put",
            "/app/api/admin/agents/bot",
            {"mailboxes": ["*"], "scopes": ["read", "send"], "send_approval": False},
        ),
        ("post", "/app/api/admin/agents/bot/token", None),
        ("delete", "/app/api/admin/agents/bot", None),
    ]
    for method, path, body in calls:
        kw: dict[str, Any] = {"headers": H}
        if body is not None:
            kw["json"] = body
        r = getattr(env.client, method)(path, **kw)
        assert (r.status_code, r.json()["detail"]) == (403, "confirm"), path
    assert managed_row(env, "bot")["send_approval"] is True
    assert authenticate(env.cfg, BOT) is not None


def test_m11_without_a_queue_nothing_leaves(env: SimpleNamespace) -> None:
    """Over REST and MCP, checked on the SMTP sink itself and in the audit."""
    approvals.unregister()
    try:
        r = env.client.post("/mailboxes/alpha/send", headers=bearer(BOT), json=MAIL)
        out = call(env, BOT, "send", {"mailbox": "alpha", **MAIL})
    finally:
        assert env.sink.messages == [], "nothing reached the SMTP server"
    assert r.status_code == 503 and "error" in out
    denied = [
        json.loads(a["fields"])["reason"]
        for a in audit_rows(env)
        if a["action"] == "send" and a["outcome"] == "denied"
    ]
    assert denied == ["no_approval_queue", "no_approval_queue"]
    assert rows(env) == []


def test_m15_an_expired_send_cannot_be_approved_even_unswept(env: SimpleNamespace) -> None:
    pid = ask(env)["pending_id"]
    with env.store._conn() as db:
        db.execute("UPDATE pending_sends SET expires_at = '2000-01-01T00:00:00+00:00'")
    # Straight to approve, nothing read it first.
    assert env.client.post(f"/app/api/approvals/{pid}/approve", headers=H).status_code == 409
    assert env.sink.messages == [] and env.store.pending(pid)["status"] == "expired"


def test_m23_sends_need_the_send_scope(env: SimpleNamespace) -> None:
    r = env.client.post(
        "/app/api/admin/agents",
        headers=H,
        json={"name": "reader", "mailboxes": ["*"], "scopes": ["read"]},
    )
    token = r.json()["token"]
    pid = ask(env)["pending_id"]
    assert env.client.get("/sends", headers=bearer(token)).status_code == 403
    assert env.client.get(f"/sends/{pid}", headers=bearer(token)).status_code == 403
    names = [t["name"] for t in mcp(env, token, "tools/list", {})["tools"]]
    assert "send_status" not in names


def test_m24_approving_checks_the_from_address_again(env: SimpleNamespace) -> None:
    pid = ask(env, from_address="alpha@example.org")["pending_id"]
    q = env.queue
    content = q.content(env.store.pending(pid))
    with env.store._conn() as db:
        db.execute(
            "UPDATE pending_sends SET payload = ? WHERE id = ?",
            (q._seal({**content, "from_address": "ceo@example.org"}), pid),
        )
    done = env.client.post(f"/app/api/approvals/{pid}/approve", headers=H).json()
    assert done["status"] == "rejected" and done["reason"] == "grant_changed"
    assert env.sink.messages == []
