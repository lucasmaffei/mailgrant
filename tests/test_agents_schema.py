"""Groundwork for agent pages and approvals: config, database upgrade, revoking, last use."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mailgrant import audit
from mailgrant.config import ConfigError, load_config
from mailgrant.grants import authenticate
from mailgrant.server import create_app
from mailgrant.web.managed import Managed
from mailgrant.web.store import Store

ORIGIN = "https://mail.example.org"
TOKEN = "EXAMPLE-hermes-token"

MAILBOX = """
mailboxes:
  - name: alpha
    imap: {host: mail.invalid, username: alpha@example.org, password: secret-a}
    smtp: {host: mail.invalid, username: alpha@example.org, password: secret-a,
      from_address: alpha@example.org}
"""


def hermes(extra: str = "", name: str = "hermes", token: str = TOKEN) -> str:
    return f'{{name: {name}, token: "{token}", mailboxes: [alpha], scopes: [read, send]{extra}}}'


def write(tmp_path: Path, agent: str, web: bool = True, manage: bool = True) -> str:
    body = f"agents:\n  - {agent}\n" + MAILBOX
    if web:
        body += f"""
web:
  origin: {ORIGIN}
  data_dir: {tmp_path / "data"}
  poll_seconds: 3600
  manage: {"true" if manage else "false"}
  user: {{name: lucas}}
"""
    p = tmp_path / "config.yaml"
    p.write_text(body)
    return str(p)


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MAILGRANT_SECRET_KEY", "test-key-for-mailgrant")
    monkeypatch.setattr("mailgrant.web.watcher.Watcher.start", lambda self: False)
    yield
    audit.clear_sinks()


def test_send_approval_without_the_web_app_refuses_to_start(tmp_path: Path) -> None:
    agent = hermes(", send_approval: true")
    with pytest.raises(ConfigError, match="send_approval needs the web app"):
        load_config(write(tmp_path, agent, web=False))
    cfg = load_config(write(tmp_path, agent))
    assert cfg.agents[0].send_approval and cfg.web is not None and cfg.web.approval_hours == 24


def test_existing_agents_keep_sending_at_once(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, hermes()))
    who = authenticate(cfg, TOKEN)
    assert who is not None and who.approval is False and cfg.agents[0].enabled


# The tables of v0.12.1, with what a running instance has in them.
OLD_SCHEMA = """
CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL, last_seen_at TEXT, user_agent TEXT, confirmed_at TEXT);
CREATE TABLE prefs (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, agent TEXT NOT NULL,
    via TEXT NOT NULL, action TEXT NOT NULL, outcome TEXT NOT NULL, mailbox TEXT, uid TEXT,
    message_id TEXT, in_reply_to TEXT, fields TEXT NOT NULL);
CREATE TABLE managed_mailboxes (name TEXT PRIMARY KEY, data TEXT NOT NULL,
    updated_at TEXT NOT NULL);
CREATE TABLE managed_agents (name TEXT PRIMARY KEY, data TEXT NOT NULL,
    updated_at TEXT NOT NULL);
"""


def test_a_0_12_database_upgrades_in_place(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    db = sqlite3.connect(data / "mailgrant.db")
    db.executescript(OLD_SCHEMA)
    db.execute(
        "INSERT INTO audit (ts, agent, via, action, outcome, mailbox, uid, fields) "
        "VALUES ('2026-11-01T10:00:00+00:00', 'hermes', 'agent', 'get_message', 'ok', "
        "'alpha', '7', '{}')"
    )
    row = {
        "name": "hermes",
        "description": "",
        "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest(),
        "mailboxes": ["*"],
        "scopes": ["read", "send"],
        "token_created_at": None,
    }
    db.execute("INSERT INTO managed_agents VALUES ('hermes', ?, 'x')", (json.dumps(row),))
    db.execute("INSERT INTO prefs VALUES ('managed_imported', '\"2026-11-01\"')")
    db.execute("INSERT INTO prefs VALUES ('config_version', '1')")
    db.commit()
    db.close()

    store = Store(str(data))
    with sqlite3.connect(data / "mailgrant.db") as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
        assert {"pending_sends", "agent_seen", "audit_agent_ts"} <= tables
        assert db.execute("SELECT COUNT(*) FROM audit").fetchone()[0] == 1
    assert store.last_seen() == {"hermes": ("2026-11-01T10:00:00+00:00", None)}
    # The old agent row, without the new fields, loads as before.
    cfg = load_config(write(tmp_path, hermes(name="other", token="x-" + TOKEN)))
    managed = Managed(cfg, store)
    managed.bootstrap()
    found = next(a for a in cfg.agents if a.name == "hermes")
    assert found.enabled and not found.send_approval
    assert authenticate(cfg, TOKEN) is not None
    # Opening it again changes nothing (several workers start at once).
    Store(str(data))


def test_revoke_stops_the_token_and_a_new_token_brings_it_back(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, hermes()))
    managed = Managed(cfg, Store(cfg.web.data_dir))  # type: ignore[union-attr]
    managed.bootstrap()
    agent = managed.revoke_agent("hermes")
    assert not agent.enabled and "enabled: false" in managed.export_yaml()
    assert authenticate(cfg, TOKEN) is None
    fresh = managed.rotate_token("hermes")
    assert authenticate(cfg, fresh) is not None
    assert authenticate(cfg, TOKEN) is None, "the revoked token stays dead"
    assert "enabled: false" not in managed.export_yaml()


def test_last_use_counts_calls_that_leave_no_audit_line(tmp_path: Path) -> None:
    cfg = load_config(write(tmp_path, hermes()))
    with TestClient(create_app(cfg), base_url=ORIGIN) as client:
        store: Store = client.app.state.web_store  # type: ignore[attr-defined]
        assert (
            client.get("/whoami", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
        )
        ts, via = store.last_seen()["hermes"]
        assert via == "rest"
        # Written at most once a minute per agent, so polling costs nothing.
        client.get("/whoami", headers={"Authorization": f"Bearer {TOKEN}"})
        assert store.last_seen()["hermes"] == (ts, "rest")
        # A bad token is nobody.
        client.get("/whoami", headers={"Authorization": "Bearer nope"})
        assert set(store.last_seen()) == {"hermes"}
