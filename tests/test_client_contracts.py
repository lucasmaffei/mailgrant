"""The calls two known clients make, exactly as they make them.

- A triage service: REST /whoami, /inbox (unread since a date), reading a
  message with reader=true, /send with a reply, and mark_seen through MCP
  with a bare JSON-RPC tools/call (no MCP session), answer as JSON or SSE.
- An end-to-end test script: /mailboxes/{box}/search by from and to, then
  reading the match with reader=true.

Both keep working the same way while another agent in the same config sends
with approval. If one of these assertions has to change, a client breaks.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import imap_mock
import pytest
from fastapi.testclient import TestClient
from test_smtp_integration import smtp_sink  # noqa: F401 - fixture

from mailgrant import audit
from mailgrant.config import load_config
from mailgrant.server import create_app

ORIGIN = "https://mail.example.org"
TRIAGE = "EXAMPLE-triage-token"
SCRIPT = "EXAMPLE-script-token"
BOT = "EXAMPLE-bot-token"
HEADER_KEYS = {"uid", "mailbox", "mailbox_address", "from", "to", "subject", "date", "message_id"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, smtp_sink):  # noqa: F811
    sink, smtp_host, smtp_port = smtp_sink
    messages = {
        1: imap_mock.sample_message("Pedido 42", sender="cliente@example.org"),
        2: imap_mock.sample_message("Confirme seu e-mail", sender="entrar@example.org"),
    }
    imap, server, imap_host, imap_port = imap_mock.start(messages)
    try:
        (tmp_path / "config.yaml").write_text(f"""
agents:
  - {{name: triage, token: "{TRIAGE}", mailboxes: [alpha], scopes: [read, mark, send]}}
  - {{name: script, token: "{SCRIPT}", mailboxes: [alpha], scopes: [read]}}
  - {{name: bot, token: "{BOT}", mailboxes: ["*"], scopes: [read, send], send_approval: true}}
mailboxes:
  - name: alpha
    imap: {{host: {imap_host}, port: {imap_port}, tls: none, username: alpha@example.org,
      password: x}}
    smtp: {{host: {smtp_host}, port: {smtp_port}, tls: none, username: "", password: "",
      from_address: alpha@example.org}}
web:
  origin: {ORIGIN}
  data_dir: {tmp_path / "data"}
  poll_seconds: 3600
  user: {{name: lucas}}
""")
        monkeypatch.setattr("mailgrant.web.watcher.Watcher.start", lambda self: False)
        app = create_app(load_config(str(tmp_path / "config.yaml")))
        with TestClient(app, base_url=ORIGIN) as c:
            c.sink, c.imap = sink, imap  # type: ignore[attr-defined]
            # The other agent asks to send first: its mail waits, theirs doesn't.
            r = c.post(
                "/mailboxes/alpha/send",
                headers={"Authorization": f"Bearer {BOT}"},
                json={"to": ["x@example.org"], "subject": "s", "body_text": "b"},
            )
            assert r.status_code == 202
            yield c
    finally:
        server.shutdown()
        server.server_close()
        audit.clear_sinks()


def h(token: str, **extra: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token}", "content-type": "application/json", **extra}


# ── the triage service ──────────────────────────────────────────────────────


def test_triage_whoami(client: TestClient) -> None:
    r = client.get("/whoami", headers=h(TRIAGE))
    assert r.status_code == 200
    body = r.json()
    assert body["agent"] == "triage" and body["mailboxes"] == ["alpha"]
    assert set(body["scopes"]) == {"read", "mark", "send"}


def test_triage_unread_inbox(client: TestClient) -> None:
    r = client.get("/inbox?unseen=true&since=9-Dec-2026&limit=50", headers=h(TRIAGE))
    assert r.status_code == 200
    body = r.json()
    assert isinstance(body["messages"], list) and isinstance(body.get("errors", []), list)
    assert body["messages"], "the mock serves two messages"
    for m in body["messages"]:
        assert HEADER_KEYS <= set(m), m
        assert m["mailbox"] == "alpha" and m["mailbox_address"] == "alpha@example.org"
        assert m["uid"]


def test_triage_reads_a_message(client: TestClient) -> None:
    r = client.get("/mailboxes/alpha/messages/1?reader=true", headers=h(TRIAGE))
    assert r.status_code == 200
    body = r.json()
    assert {"subject", "from", "to", "date", "message_id", "body_text", "body_reader"} <= set(body)
    assert body["subject"] == "Pedido 42"


def test_triage_sends_a_reply_at_once(client: TestClient) -> None:
    pedido = {
        "to": ["cliente@example.org"],
        "subject": "Re: Pedido 42",
        "body_text": "Sai amanhã.",
        "in_reply_to": "<Pedido-42@example.com>",
        "references": None,
    }
    r = client.post("/mailboxes/alpha/send", headers=h(TRIAGE), content=json.dumps(pedido))
    assert r.status_code == 200
    body = r.json()
    assert body["message_id"] and body["subject"] == "Re: Pedido 42"
    assert "cliente@example.org" in body["to"]
    assert len(client.sink.messages) == 1  # type: ignore[attr-defined]


def mcp_bare(client: TestClient, token: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """One tools/call, no initialize, no session id, like the triage service."""
    r = client.post(
        "/mcp",
        headers=h(token, accept="application/json, text/event-stream"),
        content=json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": args},
            }
        ),
    )
    assert r.status_code == 200, r.text
    text = r.text.strip()
    if not text.startswith("{"):
        text = [line[5:].strip() for line in text.split("\n") if line.startswith("data:")][-1]
    return json.loads(text)


def test_triage_marks_seen_through_mcp(client: TestClient) -> None:
    d = mcp_bare(client, TRIAGE, "mark_seen", {"mailbox": "alpha", "uid": "1"})
    assert "error" not in d and not d["result"].get("isError")
    assert json.loads(d["result"]["content"][0]["text"]) == {"ok": True}
    stores = [c for c in client.imap.commands if "STORE" in c.upper()]  # type: ignore[attr-defined]
    assert stores and "+FLAGS" in stores[0] and "\\Seen" in stores[0]


def test_triage_errors_keep_their_codes(client: TestClient) -> None:
    assert client.get("/inbox", headers=h("wrong")).status_code == 401
    assert client.get("/mailboxes/zeta/messages/1", headers=h(TRIAGE)).status_code == 404
    assert client.get("/mailboxes/alpha/messages/1", headers=h(TRIAGE)).json()["subject"]
    no_send = client.post(
        "/mailboxes/alpha/send",
        headers=h(SCRIPT),
        content=json.dumps({"to": ["a@example.org"], "subject": "s", "body_text": "b"}),
    )
    assert no_send.status_code == 403


# ── the end-to-end script ───────────────────────────────────────────────────


@pytest.mark.parametrize("box", ["alpha", "alpha@example.org"])
def test_script_searches_and_reads(client: TestClient, box: str) -> None:
    r = client.get(
        f"/mailboxes/{box}/search?from=entrar%40example.org&to=bob%40example.com&limit=50",
        headers={"authorization": f"Bearer {SCRIPT}"},
    )
    assert r.status_code == 200
    found = r.json()["messages"]
    assert found and {"uid", "subject", "date", "from"} <= set(found[0])
    uid = next(m["uid"] for m in found if m["subject"] == "Confirme seu e-mail")
    full = client.get(
        f"/mailboxes/{box}/messages/{uid}?reader=true",
        headers={"authorization": f"Bearer {SCRIPT}"},
    )
    assert full.status_code == 200 and "hello from the mock imap server" in json.dumps(full.json())
