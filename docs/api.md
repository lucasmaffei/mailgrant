# MCP tools and REST API

Agents reach the gateway at `/mcp` (MCP, Streamable HTTP) or through the REST
routes below. Both use the same bearer token and the same grants. To connect a
client, see [connect-agents.md](connect-agents.md).

## MCP tools

| Scope | Tools |
|---|---|
| — | `whoami` |
| `read` | `mailboxes`, `inbox`, `list_folders`, `list_messages`, `search`, `get_message` |
| `mark` | `mark_seen` |
| `delete` | `delete_message` |
| `send` | `send`, and `send_status` for agents whose mail needs approval |

Reading never changes a message: folders are opened read-only (`EXAMINE`), so
the Seen flag stays as the humans left it.

Every tool takes a `mailbox` argument (name or address) where it applies;
`inbox` searches every granted mailbox at once.

## REST API

All routes except `/health` need `Authorization: Bearer <token>`.

| Method | Path | Scope | Does |
|---|---|---|---|
| `GET` | `/health` | — | Liveness, always open |
| `GET` | `/whoami` | — | This token's agent, scopes and mailboxes |
| `GET` | `/mailboxes` | read | Granted mailboxes |
| `GET` | `/inbox` | read | Unified search across granted mailboxes |
| `GET` | `/mailboxes/{name}/folders` | read | IMAP folders |
| `GET` | `/mailboxes/{name}/messages?folder=&limit=&search=` | read | Newest-first headers (raw IMAP search) |
| `GET` | `/mailboxes/{name}/search?from=&subject=&…` | read | Structured search in one mailbox |
| `GET` | `/mailboxes/{name}/messages/{uid}?folder=&reader=` | read | Full message; `reader=true` adds `body_reader` |
| `POST` | `/mailboxes/{name}/messages/{uid}/seen` | mark | Body `{"seen": true\|false}` |
| `DELETE` | `/mailboxes/{name}/messages/{uid}?folder=&permanent=` | delete | Move to trash, or erase |
| `POST` | `/mailboxes/{name}/send` | send | Send (see below) |
| `GET` | `/sends/{pending_id}?wait=` | send | A send waiting for approval: its state (`wait` ≤ 30 s waits for a decision) |
| `GET` | `/sends?status=pending\|all` | send | This agent's sends waiting for approval, or all of them |

`{name}` also accepts the mailbox address. `/inbox` and `/search` take `from`,
`to`, `subject`, `body`, `text`, `since`, `before` (IMAP dates like
`14-Oct-2026`), `unseen`, `seen`, `flagged`, `answered`, `larger_than`,
`smaller_than`, `folder` and `limit` (≤ 500); `/inbox` also takes `mailbox`
(CSV of names or addresses). The OpenAPI schema is at `/openapi.json` (token required).

```bash
# Unread mail in every mailbox this token can read
curl -s -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:8000/inbox?unseen=true&limit=20"

# Reply inside a thread
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  http://127.0.0.1:8000/mailboxes/contact/send -d '{
    "to": ["client@example.com"], "subject": "Re: Order 42",
    "body_text": "It ships tomorrow.", "in_reply_to": "<original-message-id@example.com>"
  }'
```

Send body:

```json
{
  "to": ["client@example.com"], "cc": [], "bcc": [],
  "subject": "Re: Order 42",
  "body_text": "…", "body_html": null,
  "in_reply_to": "<original-message-id@example.com>",
  "references": null, "reply_to": null, "from_address": null
}
```

Errors are JSON `{"detail": "…"}`: `401` bad or missing token · `403` scope
missing or `from_address` not allowed · `404` mailbox unknown **or not
granted** · `409` mailbox lacks IMAP/SMTP · `502` the mail server refused.

## Sends that wait for approval

An agent configured with `send_approval: true` does not send at once. Its
`send` (REST or MCP) answers **`202 Accepted`** with nothing sent yet:

```json
{"pending_id": "ps_Vb3…", "status": "pending_approval", "mailbox": "contact",
 "to": ["client@example.com"], "cc": [], "bcc": [], "created_at": "…",
 "expires_at": "…", "status_url": "/sends/ps_Vb3…"}
```

The person gets a push notification and approves the email as it is, or
refuses it with a note, in the web app (no editing). The agent learns the
outcome from `GET /sends/{pending_id}` (or the MCP tool `send_status`), which
returns the same object with `status` one of:

| `status` | Also carries | Meaning |
|---|---|---|
| `pending_approval` | | Still waiting (or being sent right now) |
| `sent` | `message_id`, maybe `copy_error` | Approved and sent. `copy_error` means the mail left but its copy in Sent failed: don't send it again |
| `rejected` | `reason` | Refused; `reason` is the person's note, or `grant_changed` if the agent lost the right to send in the meantime |
| `expired` | | Nobody decided within `web.approval_hours` (24 h by default) |
| `failed` | `error` | Approved, but the mail server refused it |

`?wait=30` holds the request until something changes, so an agent can poll
calmly; an agent holds two such waits at a time, and a third answers at once.
Only the agent that asked can see its sends; another token gets `404`, and so
does an agent removed and made again under the same name.
`whoami` says `"send_approval": true` for such an agent, and its MCP tool list
gains `send_status` (other agents don't see it).

More answers are specific to it: `422` when the email would fail anyway (an
address that isn't one, a line break in a header), so it never waits for
nothing · `503` when the approval queue is not running (the web app is off):
the email is refused, never sent without approval · `429` when 50 of its
sends are already waiting.

A client that expects the email to have left when `send` returns breaks with
this switch on; leave it off for those.
