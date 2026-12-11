"""The page for one agent: last use, calls per day, refusals, idle warning, revoke."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_manage import HERMES, H, bearer, client_for, sign_in, write_config

from mailgrant import audit
from mailgrant.web.agents_api import STALE_DAYS


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MAILGRANT_SECRET_KEY", "test-key-for-mailgrant")
    yield
    audit.clear_sinks()


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with client_for(write_config(tmp_path), monkeypatch) as c:
        sign_in(c, monkeypatch)
        c.headers.update(H)
        yield c


def add(c: TestClient, ts: datetime, action: str, outcome: str = "ok", **fields: str) -> None:
    db = sqlite3.connect(Path(c.app.state.web_store.path))  # type: ignore[attr-defined]
    with db:
        db.execute(
            "INSERT INTO audit (ts, agent, via, action, outcome, mailbox, fields) "
            "VALUES (?, 'hermes', 'agent', ?, ?, 'alpha', ?)",
            (ts.isoformat(timespec="seconds"), action, outcome, json.dumps(fields)),
        )
    db.close()


def hermes(c: TestClient) -> dict:
    return next(a for a in c.get("/app/api/agents").json()["agents"] if a["name"] == "hermes")


def test_the_list_shows_grants_and_last_use(client: TestClient) -> None:
    a = hermes(client)
    assert a["mailboxes"] == "*" and a["scopes"] == ["read", "send"]
    assert a["enabled"] and not a["send_approval"] and a["pending"] == 0
    # Imported from the config and never used: no date to count from, so it is flagged.
    assert a["last_seen"] is None and a["idle_days"] is None and a["stale"]
    assert client.get("/whoami", headers=bearer(HERMES)).status_code == 200
    a = hermes(client)
    assert a["last_via"] == "rest" and a["idle_days"] == 0 and not a["stale"]


def test_idle_shows_from_two_weeks(client: TestClient) -> None:
    add(client, datetime.now(timezone.utc) - timedelta(days=STALE_DAYS - 1), "get_message")
    a = hermes(client)
    assert a["idle_days"] == STALE_DAYS - 1 and not a["stale"]
    add(client, datetime.now(timezone.utc) - timedelta(days=STALE_DAYS + 9), "search")
    assert hermes(client)["idle_days"] == STALE_DAYS - 1, "the latest call counts"


def test_a_month_without_calls_is_stale(client: TestClient) -> None:
    add(client, datetime.now(timezone.utc) - timedelta(days=STALE_DAYS + 9), "search")
    a = hermes(client)
    assert a["idle_days"] == STALE_DAYS + 9 and a["stale"]


def test_calls_per_day_follow_the_persons_calendar(client: TestClient) -> None:
    today = datetime.now(timezone.utc).date()
    late = datetime.combine(today - timedelta(days=2), datetime.min.time(), timezone.utc)
    late += timedelta(hours=1, minutes=30)  # 22:30 the day before, in São Paulo
    add(client, late, "get_message")
    add(client, late, "get_message")
    add(client, late, "send")
    add(client, late, "send", "error")
    add(client, late, "mark_seen")
    add(client, late, "inbox")
    add(client, late, "delete", "denied", reason="scope")

    def day(tz: int, d: int) -> dict:
        r = client.get("/app/api/agents/hermes", params={"tz": tz})
        assert r.status_code == 200
        body = r.json()
        assert len(body["series"]) == 30 and body["series"][-1]["day"] == today.isoformat()
        assert body["lists"] == 1, "inbox polling is counted apart, not drawn"
        return next(
            s for s in body["series"] if s["day"] == (today - timedelta(days=d)).isoformat()
        )

    utc = day(0, 2)
    assert (utc["read"], utc["sent"], utc["other"], utc["denied"]) == (2, 1, 2, 1)
    assert day(-180, 3)["read"] == 2 and day(-180, 2)["read"] == 0
    denials = client.get("/app/api/agents/hermes").json()["denials"]
    assert [(d["action"], d["reason"], d["mailbox"]) for d in denials] == [
        ("delete", "scope", "alpha@example.org")
    ]


def test_bad_requests(client: TestClient) -> None:
    assert client.get("/app/api/agents/nobody").status_code == 404
    assert client.get("/app/api/agents/hermes", params={"days": 400}).status_code == 422
    client.cookies.clear()
    assert client.get("/app/api/agents").status_code == 401


def test_revoke_kills_the_token_and_a_new_one_brings_it_back(client: TestClient) -> None:
    assert client.post("/app/api/admin/agents/hermes/revoke").status_code == 200
    assert client.get("/whoami", headers=bearer(HERMES)).status_code == 401
    a = hermes(client)
    assert not a["enabled"] and not a["stale"], "a revoked agent is no longer nagged about"
    fresh = client.post("/app/api/admin/agents/hermes/token").json()["token"]
    assert client.get("/whoami", headers=bearer(fresh)).status_code == 200
    assert client.get("/whoami", headers=bearer(HERMES)).status_code == 401
    a = hermes(client)
    assert a["enabled"] and a["token_created_at"] is not None
