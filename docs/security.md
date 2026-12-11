# Security notes

- **Run it behind TLS.** Tokens and mail travel through it. Compose binds `127.0.0.1` by default; expose it only through an HTTPS reverse proxy.
- **The config holds mailbox passwords.** Prefer `${VAR}` references or `MAILGRANT_CONFIG_B64` from your platform's secret store; never commit a filled-in `config.yaml`.
- **Tokens are compared in constant time**, and every candidate is compared on every request.
- **IMAP command injection** is blocked at the boundary: control characters in folder names are rejected, folder names are quoted, UIDs are digits only.
- **Delete never erases by surprise**: trash first, `UID EXPUNGE` for exactly one message, refusal on servers without UIDPLUS.
- **The web app** signs in with passkeys only, keeps sessions in `HttpOnly`/`SameSite=Strict` cookies, checks `Origin` on every change, serves a CSP that loads nothing from other origins, and shows HTML mail sanitized in a sandboxed frame where no script can run. Details in [web-app.md](web-app.md#security-model).
- **Sends that wait for approval** are stored encrypted (the same key as the managed passwords) until they are decided or expire, then the content is erased and only who, where and when stay. Approving checks the agent's grant again, so a send whose agent lost the right is not used. Without the web app the approval queue isn't running, and such an agent's mail is refused, never sent unapproved. Approving needs the `send` scope, like writing an email in the app. The log and its export show only the mailboxes the signed-in person may see.
- **The log stores no message content.** The Log screen reads subjects from IMAP for the rows on screen, with the signed-in person's own grant, and keeps them nowhere; exports carry metadata only.
- **Revoking a token** stops it at once and keeps the agent's history; only a new token brings the agent back.
- **A token is only as narrow as its grant.** Give agents the fewest mailboxes and scopes that do the job; reserve `"*"` for agents you'd trust with all of them.

Found a vulnerability? Please follow [SECURITY.md](../SECURITY.md) instead of opening a public issue.
