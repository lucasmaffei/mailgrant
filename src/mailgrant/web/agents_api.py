"""The agents screens of the web app: who has a token, what each one did, and when.

Everything here is read from the audit history (metadata only, see audit.py)
and the agents' grants. Nothing from a message is stored for these screens.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Query

from ..config import ALL_MAILBOXES, Config, MailboxConfig
from ..grants import Principal
from .store import Store, now

# "Idle for N days" shows from this many days without a call.
STALE_DAYS = 14
READS = {"get_message", "search", "list_messages", "list_folders"}


def parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def build_agents_router(
    cfg: Config,
    store: Store,
    person: Callable[..., Principal],
    address: Callable[[MailboxConfig], str],
    approvals: Any = None,
    token_dates: Callable[[], dict[str, str | None]] | None = None,
) -> APIRouter:
    router = APIRouter()

    def boxes(refs: list[str]) -> Any:
        if ALL_MAILBOXES in refs:
            return "*"
        return [address(m) for ref in refs if (m := cfg.find(ref)) is not None]

    def pending_by_agent() -> Counter[str]:
        if approvals is None:
            return Counter()
        approvals.expire_due()
        return Counter(r["agent"] for r in store.pending_rows("pending"))

    def view(a: Any, seen: dict[str, tuple[str, str | None]], pending: Counter[str]) -> dict:
        last, via = seen.get(a.name, (None, None))
        created = (token_dates() if token_dates else {}).get(a.name)
        since = parse(last) or parse(created)
        idle = (now() - since).days if since else None
        return {
            "name": a.name,
            "description": a.description,
            "mailboxes": boxes(a.mailboxes),
            "scopes": list(a.scopes),
            "send_approval": a.send_approval,
            "enabled": a.enabled,
            "token_created_at": created,
            "last_seen": last,
            "last_via": via,
            # Days without a call, counted from the token when it never called.
            "idle_days": idle,
            "stale": a.enabled and (idle is None or idle >= STALE_DAYS),
            "pending": pending.get(a.name, 0),
        }

    @router.get("/agents")
    def agents(who: Principal = Depends(person)) -> dict[str, Any]:
        seen, pending = store.last_seen(), pending_by_agent()
        return {
            "agents": [view(a, seen, pending) for a in cfg.agents],
            "legacy_tokens": len(cfg.auth.tokens),
            "stale_days": STALE_DAYS,
        }

    @router.get("/agents/{name}")
    def agent(
        name: str,
        days: int = Query(30, ge=7, le=90),
        tz: int = Query(0, ge=-840, le=840, description="Minutes east of UTC"),
        who: Principal = Depends(person),
    ) -> dict[str, Any]:
        found = next((a for a in cfg.agents if a.name == name), None)
        if found is None:
            raise HTTPException(404, "unknown agent")
        out = view(found, store.last_seen(), pending_by_agent())
        # One bucket per day of the person's calendar, oldest first.
        offset = timedelta(minutes=tz)
        today = (now() + offset).date()
        first = today - timedelta(days=days - 1)
        start = datetime.combine(first, datetime.min.time(), tzinfo=timezone.utc) - offset
        series: dict[str, Counter[str]] = {
            (first + timedelta(days=i)).isoformat(): Counter() for i in range(days)
        }
        lists = 0
        for r in store.agent_events(name, start):
            day = (datetime.fromisoformat(r["ts"]) + offset).date().isoformat()
            if day not in series:
                continue
            if r["outcome"] == "denied":
                series[day]["denied"] += 1
            elif r["action"] == "inbox":
                lists += 1  # an agent that polls would drown the rest
            elif r["action"] in READS:
                series[day]["read"] += 1
            elif r["action"] == "send" and r["outcome"] == "ok":
                series[day]["sent"] += 1
            else:
                series[day]["other"] += 1
        out["series"] = [
            {"day": d, **{k: c.get(k, 0) for k in ("read", "sent", "other", "denied")}}
            for d, c in series.items()
        ]
        out["lists"] = lists
        out["denials"] = [
            {
                "id": r["id"],
                "ts": r["ts"],
                "agent": r["agent"],
                "action": r["action"],
                "outcome": r["outcome"],
                "mailbox": (m := cfg.get(r["mailbox"] or "")) and address(m) or r["mailbox"],
                "mailbox_name": r["mailbox"],
                "reason": json.loads(r["fields"] or "{}").get("reason"),
            }
            for r in store.agent_denials(name)
        ]
        return out

    return router
