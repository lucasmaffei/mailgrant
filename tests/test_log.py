"""The full log: filters, cursor, export, and subjects read live and kept nowhere."""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import imap_mock
import pytest
from fastapi.testclient import TestClient
from test_manage import H, sign_in

from mailgrant import audit
from mailgrant.config import load_config
from mailgrant.server import create_app
from mailgrant.web import log_api

ORIGIN = "https://mail.example.org"
SUBJECT = "Pedido 42 do cliente"


def write_config(tmp_path: Path, port: int) -> str:
    body = f"""
agents:
  - {{name: hermes, token: "EXAMPLE-hermes", mailboxes: ["*"], scopes: [read, send]}}
  - {{name: atlas, token: "EXAMPLE-atlas", mailboxes: [alpha], scopes: [read]}}
mailboxes:
  - name: alpha
    imap: {{host: 127.0.0.1, port: {port}, tls: none, username: alpha@example.org,
      password: a}}
    smtp: {{host: mail.invalid, username: alpha@example.org, password: a,
      from_address: alpha@example.org, save_copy_to: Sent}}
  - name: beta
    imap: {{host: mail.invalid, username: beta@example.org, password: b}}
web:
  origin: {ORIGIN}
  data_dir: {tmp_path / "data"}
  poll_seconds: 3600
  user: {{name: lucas, mailboxes: [alpha], scopes: [read, mark, send]}}
"""
    p = tmp_path / "config.yaml"
    p.write_text(body)
    return str(p)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MAILGRANT_SECRET_KEY", "test-key-for-mailgrant")
    monkeypatch.setattr("mailgrant.web.watcher.Watcher.start", lambda self: False)
    messages = {1: imap_mock.sample_message(SUBJECT), 2: imap_mock.sample_message("Outro")}
    imap, server, _host, port = imap_mock.start(messages)
    try:
        cfg = load_config(write_config(tmp_path, port))
        with TestClient(create_app(cfg), base_url=ORIGIN) as client:
            sign_in(client, monkeypatch)
            client.headers.update(H)
            yield SimpleNamespace(client=client, imap=imap, data=tmp_path / "data")
    finally:
        server.shutdown()
        server.server_close()
        audit.clear_sinks()


T0 = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


def add(env: SimpleNamespace, minutes: int, agent: str, action: str, outcome: str = "ok", **f: Any):
    store = env.client.app.state.web_store
    entry = {
        "ts": (T0 + timedelta(minutes=minutes)).isoformat(timespec="seconds"),
        "agent": agent,
        "action": action,
        "outcome": outcome,
        **f,
    }
    store.add_audit(entry, "person" if agent == "lucas" else "agent")


def seed(env: SimpleNamespace) -> None:
    add(env, 0, "hermes", "get_message", mailbox="alpha", uid="1", folder="INBOX")
    add(env, 1, "hermes", "inbox", mailbox="alpha")
    add(env, 2, "hermes", "send", mailbox="alpha", message_id="<Outro@example.com>", to=["c@x.org"])
    add(env, 3, "atlas", "delete_message", "denied", mailbox="alpha", uid="2", reason="scope")
    add(env, 4, "hermes", "get_message", mailbox="beta", uid="9")
    add(env, 5, "lucas", "approve_send", pending_id="p1")
    add(env, 6, "hermes", "send", "pending", mailbox="alpha", pending_id="p1", to=["=cmd@x.org"])
    add(env, 1440 * 3, "atlas", "search", mailbox="alpha")


def log(env: SimpleNamespace, **params: Any) -> dict[str, Any]:
    r = env.client.get("/app/api/log", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def actions(body: dict[str, Any]) -> list[str]:
    return [f"{e['agent']}:{e['action']}:{e['outcome']}" for e in body["entries"]]


def test_each_filter(env: SimpleNamespace) -> None:
    seed(env)
    everything = actions(log(env))
    assert "hermes:inbox:ok" not in everything, "inbox polling is left out unless asked for"
    assert "lucas:approve_send:ok" not in everything, "agents only by default"
    assert everything[0] == "atlas:search:ok", "newest first"
    assert actions(log(env, agent="atlas")) == ["atlas:search:ok", "atlas:delete_message:denied"]
    assert actions(log(env, who="person")) == ["lucas:approve_send:ok"]
    assert "lucas:approve_send:ok" in actions(log(env, who="all"))
    assert actions(log(env, mailbox="alpha", agent="atlas")) == [
        "atlas:search:ok",
        "atlas:delete_message:denied",
    ]
    assert actions(log(env, action="list")) == ["hermes:inbox:ok"]
    assert actions(log(env, action="send")) == ["hermes:send:pending", "hermes:send:ok"]
    assert actions(log(env, outcome="denied")) == ["atlas:delete_message:denied"]
    # Times come from the browser with its own offset.
    day = log(env, since="2026-11-20T09:00:00-03:00", until="2026-11-21T00:00:00Z")
    assert len(day["entries"]) == 4 and "atlas:search:ok" not in actions(day)
    assert actions(log(env, since="2026-11-22T00:00:00+00:00")) == ["atlas:search:ok"]
    for bad in ({"since": "yesterday"}, {"action": "nope"}, {"outcome": "x"}, {"who": "x"}):
        assert env.client.get("/app/api/log", params=bad).status_code == 422


def test_only_the_persons_mailboxes(env: SimpleNamespace) -> None:
    """Review item 4: the person sees alpha only; beta's entries stay out of
    the log, its filter and the export, and beta isn't offered as a filter."""
    seed(env)
    body = log(env, who="all")
    assert all(e["mailbox_name"] in ("alpha", None) for e in body["entries"])
    assert "lucas:approve_send:ok" in actions(body), "entries about no mailbox stay"
    assert [m["name"] for m in body["mailboxes"]] == ["alpha"]
    assert log(env, mailbox="beta")["entries"] == []
    for fmt in ("csv", "json"):
        r = env.client.get("/app/api/log/export", params={"format": fmt, "who": "all"})
        assert r.status_code == 200 and "beta" not in r.text
        if fmt == "json":
            got = [e["id"] for e in json.loads(r.text)["entries"] if e["action"] != "log_export"]
            assert got == [e["id"] for e in body["entries"]]


def test_entries_say_where_the_message_is(env: SimpleNamespace) -> None:
    seed(env)
    read = next(e for e in log(env)["entries"] if e["action"] == "get_message")
    assert read["mailbox"] == "alpha@example.org" and read["mailbox_name"] == "alpha"
    first = log(env, mailbox="alpha", action="read", agent="hermes")["entries"][0]
    assert (first["uid"], first["folder"], first["mailbox"]) == ("1", "INBOX", "alpha@example.org")
    pending = log(env, outcome="pending")["entries"][0]
    assert pending["pending_id"] == "p1" and pending["to"] == ["=cmd@x.org"]


def test_the_cursor_pages_without_gaps(env: SimpleNamespace) -> None:
    seed(env)
    seen: list[int] = []
    before = None
    while True:
        params: dict[str, Any] = {"limit": 2}
        if before:
            params["before_id"] = before
        page = log(env, **params)
        seen += [e["id"] for e in page["entries"]]
        before = page["next_before"]
        if before is None:
            break
    assert seen == [e["id"] for e in log(env)["entries"]] and len(seen) == 5


def test_csv_export_has_metadata_only(env: SimpleNamespace) -> None:
    seed(env)
    r = env.client.get("/app/api/log/export", params={"format": "csv", "action": "send"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert 'filename="mailgrant-log-' in r.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert list(rows[0]) == list(log_api.COLUMNS)
    assert "subject" not in r.text.lower().split("\n")[0] and SUBJECT not in r.text
    assert [(x["agent"], x["outcome"]) for x in rows] == [("hermes", "pending"), ("hermes", "ok")]
    # A cell that a spreadsheet would run as a formula is quoted.
    assert rows[0]["to"] == "'=cmd@x.org"
    # The export is itself in the log, as the person.
    exported = log(env, who="person", action="manage")["entries"][0]
    assert exported["action"] == "log_export" and exported["agent"] == "lucas"


def test_json_export_matches_the_filter_and_stops_at_the_cap(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(env)
    r = env.client.get("/app/api/log/export", params={"format": "json"})
    body = json.loads(r.text)
    assert body["columns"] == list(log_api.COLUMNS)
    assert [e["id"] for e in body["entries"]] == [e["id"] for e in log(env)["entries"]]
    monkeypatch.setattr(log_api, "EXPORT_MAX", 3)
    r = env.client.get("/app/api/log/export", params={"format": "json"})
    assert len(json.loads(r.text)["entries"]) == 3


def test_subjects_are_read_live_with_the_persons_grant(env: SimpleNamespace) -> None:
    seed(env)
    items = [
        {"key": "a", "mailbox": "alpha", "uid": "1", "folder": "INBOX"},
        {"key": "s", "mailbox": "alpha", "message_id": "<Outro@example.com>"},
        {"key": "b", "mailbox": "beta", "uid": "9"},  # the person cannot read beta
        {"key": "gone", "mailbox": "alpha", "uid": "77"},
    ]
    r = env.client.post("/app/api/log/subjects", json={"items": items})
    assert r.status_code == 200, r.text
    found = r.json()["found"]
    assert found["a"]["subject"] == SUBJECT
    assert (found["s"]["uid"], found["s"]["folder"], found["s"]["subject"]) == (
        "2",
        "Sent",
        "Outro",
    )
    assert set(found) == {"a", "s"}
    # Only headers were fetched, and nothing was marked read.
    fetches = [c for c in env.imap.commands if " FETCH " in c.upper()]
    assert fetches and all("HEADER.FIELDS (SUBJECT MESSAGE-ID)" in c for c in fetches)
    assert not any("STORE" in c.upper() for c in env.imap.commands)
    # Nothing of it was kept.
    for f in env.data.rglob("*"):
        if f.is_file():
            assert SUBJECT.encode() not in f.read_bytes(), f


def test_subjects_refuse_bad_requests(env: SimpleNamespace) -> None:
    post = env.client.post
    assert post("/app/api/log/subjects", json={"items": "x"}).status_code == 422
    too_many = [{"key": str(i), "mailbox": "alpha", "uid": "1"} for i in range(101)]
    assert post("/app/api/log/subjects", json={"items": too_many}).status_code == 422
    assert post("/app/api/log/subjects", json={"items": [{"uid": "1"}]}).status_code == 422
    bad_uid = [{"key": "x", "mailbox": "alpha", "uid": "1:*"}]
    assert post("/app/api/log/subjects", json={"items": bad_uid}).json() == {"found": {}}


def test_the_log_needs_the_session(env: SimpleNamespace) -> None:
    env.client.cookies.clear()
    assert env.client.get("/app/api/log").status_code == 401
    assert env.client.get("/app/api/log/export").status_code == 401
    assert env.client.post("/app/api/log/subjects", json={"items": []}).status_code == 401


def test_m25_the_export_leaves_free_text_out(env: SimpleNamespace) -> None:
    """A server's error text and a refusal's detail stay off the log screen and
    the exported file."""
    add(env, 7, "hermes", "send", "error", mailbox="alpha", error="EXAMPLE-SMTP-ERROR-TEXT")
    add(env, 8, "hermes", "send", "rejected", mailbox="alpha", detail="EXAMPLE-DETAIL-TEXT")
    shown = json.dumps(log(env))
    assert "hermes" in shown
    assert "EXAMPLE-SMTP-ERROR-TEXT" not in shown and "EXAMPLE-DETAIL-TEXT" not in shown
    for fmt in ("csv", "json"):
        r = env.client.get("/app/api/log/export", params={"format": fmt})
        assert r.status_code == 200
        assert "EXAMPLE-SMTP-ERROR-TEXT" not in r.text and "EXAMPLE-DETAIL-TEXT" not in r.text
        assert "hermes" in r.text


def test_subjects_survive_odd_ids_and_a_failing_server(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review (plausible): a non-ASCII Message-ID or an IMAP BAD gave a 500."""
    items = [
        {"key": "odd", "mailbox": "alpha", "message_id": "<ação@example.org>"},
        {"key": "a", "mailbox": "alpha", "uid": "1", "folder": "INBOX"},
    ]
    r = env.client.post("/app/api/log/subjects", json={"items": items})
    assert r.status_code == 200, r.text
    assert set(r.json()["found"]) == {"a"}

    import imaplib

    def bad(*a: Any, **k: Any) -> None:
        raise imaplib.IMAP4.error("BAD command unknown")

    monkeypatch.setattr("mailgrant.imap_client._headers_of", bad, raising=False)
    r = env.client.post("/app/api/log/subjects", json={"items": items})
    assert r.status_code == 200 and r.json()["found"] == {}
