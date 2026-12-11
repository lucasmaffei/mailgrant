import { API, api, enc, h, icon, linkify, state, toast, when } from "./core.js";
import { can, refreshCounts } from "./data.js";
import { t, tn } from "./i18n.js";
import { render } from "./main.js";
import { htmlFrame } from "./thread.js";

// ── sends waiting for the person: #/approvals and #/approvals/<id> ──────────
// An agent marked "send with your approval" gets an id back instead of
// sending; the email waits here, encrypted on the server, until it is
// approved as it is or refused with a note (no editing, decision D6).

async function loadApprovals() {
  state.approvals = state.approvals || null;
  render();
  refreshCounts();
  state.approvals = (await api("/approvals?status=all")).approvals;
  render();
}

async function loadApproval(id) {
  if (state.approval?.id !== id) state.approval = null;
  render();
  state.approval = await api(`/approvals/${enc(id)}`);
  render();
}

function expiresIn(iso) {
  const hours = Math.floor((new Date(iso) - Date.now()) / 3600000);
  return hours < 1 ? t("Expires in less than an hour") : tn(hours, "Expires in {n} hour", "Expires in {n} hours");
}

function statusText(a) {
  if (a.status === "pending") return expiresIn(a.expires_at);
  if (a.status === "sending") return t("Sending…");
  if (a.status === "sent") return t("Sent {when}", { when: when(a.decided_at, { withTime: true }) });
  if (a.status === "expired") return t("Expired without an answer");
  if (a.status === "failed") return t("The mail server refused it");
  if (a.reason === "grant_changed") return t("Not sent: its permissions changed");
  return t("Refused {when}", { when: when(a.decided_at, { withTime: true }) });
}

function row(a) {
  const waiting = a.status === "pending";
  return h("a", { class: `item link-item approval-row${waiting ? " waiting" : ""}`, href: `#/approvals/${enc(a.id)}` },
    h("span", { class: "grow" },
      h("span", { class: "medium" }, waiting ? a.subject || t("(no subject)") : t("{agent} to {to}", { agent: a.agent, to: a.to.join(", ") })),
      h("span", { class: "detail" }, waiting ? `${a.agent} · ${t("To {who}.", { who: a.to.join(", ") })}` : statusText(a)),
      h("span", { class: "detail mono" }, waiting ? `${a.mailbox_address} · ${statusText(a)}` : a.mailbox_address)),
    icon("chevron"));
}

function approvalsPane() {
  const list = state.approvals;
  const waiting = (list || []).filter((a) => a.status === "pending");
  const done = (list || []).filter((a) => a.status !== "pending").slice(0, 30);
  return h("section", { class: "pane pane-detail", "aria-label": t("Approvals") },
    h("div", { class: "detail-bar" }, h("a", { class: "back", href: "#/agents" }, icon("back"), t("Agents"))),
    h("header", { class: "hdr" },
      h("div", { class: "hdr-title" }, h("div", {},
        h("h1", { class: "title" }, t("Approvals")),
        h("div", { class: "sub" }, t("Emails from agents that wait for you before they leave"))))),
    h("div", { class: "scroll padded", "data-key": "approvals" },
      list === null || list === undefined ? h("div", { class: "empty" }, t("Loading…")) : [
        h("section", { class: "section first" },
          h("h2", {}, t("Waiting")),
          h("div", { class: "plain" }, waiting.length ? waiting.map(row) :
            h("div", { class: "item" }, h("span", { class: "detail" }, t("Nothing waiting. When an agent with approval sends, the email shows up here and on your phone."))))),
        done.length > 0 && h("section", { class: "section" },
          h("h2", {}, t("Decided")),
          h("div", { class: "plain" }, done.map(row))),
      ]));
}

async function decide(a, kind) {
  state.busy = true;
  render();
  try {
    const body = kind === "reject" ? { note: state.approvalNote || "" } : undefined;
    const r = await api(`/approvals/${enc(a.id)}/${kind}`, { method: "POST", body });
    toast(r.status === "sent" ? t("Sent.") : r.status === "failed" ? t("The mail server refused it") :
      r.reason === "grant_changed" ? t("Not sent: its permissions changed") : t("Refused. {agent} gets your note when it checks.", { agent: a.agent }));
    state.approval = await api(`/approvals/${enc(a.id)}`);
    state.approvals = null;
    state.approvalRefusing = null;
    state.approvalNote = "";
    refreshCounts();
  } catch (e) {
    // Decided elsewhere meanwhile (another device, or it expired): show what happened.
    toast(e.status === 409 ? t("Already decided.") : e.message);
    try { state.approval = await api(`/approvals/${enc(a.id)}`); } catch { /* keep the page */ }
  } finally {
    state.busy = false;
    render();
  }
}

function fact(label, value, mono = false) {
  if (!value || (Array.isArray(value) && !value.length)) return null;
  return h("div", { class: "item" }, h("span", { class: "grow" },
    h("span", {}, label), h("span", { class: mono ? "detail mono" : "detail" }, Array.isArray(value) ? value.join(", ") : value)));
}

function approvalPage() {
  const id = decodeURIComponent(location.hash.split("/")[2] || "");
  const a = state.approval;
  const back = h("div", { class: "detail-bar" }, h("a", { class: "back", href: "#/approvals" }, icon("back"), t("Approvals")));
  if (!a || a.id !== id) return h("section", { class: "pane pane-detail", "aria-label": t("Approvals") }, back, h("div", { class: "empty" }, t("Loading…")));
  const waiting = a.status === "pending";
  return h("section", { class: "pane pane-detail", "aria-label": t("{agent} wants to send an email", { agent: a.agent }) },
    back,
    h("header", { class: "hdr" },
      h("div", { class: "hdr-title" }, h("div", {},
        h("h1", { class: "title long" }, t("{agent} wants to send an email", { agent: a.agent })),
        waiting && h("div", { class: "sub" }, statusText(a))))),
    h("div", { class: "scroll padded", "data-key": `approval:${a.id}` },
      !waiting && h("p", { class: `callout${a.status === "sent" ? "" : " warn"}` }, statusText(a),
        a.status === "rejected" && a.reason && a.reason !== "grant_changed" ? ` · ${t("Your note: {note}", { note: a.reason })}` : "",
        a.status === "failed" && a.error ? ` · ${a.error}` : ""),
      h("div", { class: "plain facts" },
        fact(t("From"), a.from_address || a.mailbox_address, true),
        fact(t("To"), a.to, true),
        fact(t("Cc"), a.cc, true),
        fact(t("Bcc"), a.bcc, true),
        fact(t("Reply to"), a.reply_to, true),
        a.in_reply_to && fact(t("In reply to"), t("an earlier email in the conversation"))),
      a.has_content ? h("section", { class: "section approval-mail" },
        h("h2", { class: "approval-subject" }, a.subject || t("(no subject)")),
        a.html ? htmlFrame(`${API}/approvals/${enc(a.id)}/html`, `approval/${a.id}`, a.subject || t("(no subject)")) :
          h("div", { class: "approval-body" }, linkify(a.body_text || ""))) :
        h("p", { class: "note tight" }, t("The content was erased once it was decided; only who, where and when are kept.")),
      waiting && h("div", { class: "approval-actions" },
        state.approvalRefusing === a.id ? [
          h("label", { class: "note tight", for: "note" }, t("A note for {agent} (optional). It reads it when it checks the send.", { agent: a.agent })),
          // Kept in state: a redraw (new counts, a toast) must not wipe what was typed.
          h("textarea", { id: "note", class: "approval-note", rows: 3, maxlength: 500, onInput: (e) => { state.approvalNote = e.target.value; } }, state.approvalNote || ""),
          h("div", { class: "btn-row" },
            h("button", { type: "button", class: "btn quiet small", disabled: state.busy, onClick: () => { state.approvalRefusing = null; render(); } }, t("Cancel")),
            h("button", { type: "button", class: "btn quiet small danger", disabled: state.busy, onClick: () => decide(a, "reject") }, t("Refuse"))),
        ] : [
          // Approving sends it: without the send permission, only refusing is left.
          !can("send") && h("p", { class: "note tight" }, t("You can't send email from mailgrant, so you can refuse this one but not approve it.")),
          h("div", { class: "btn-row" },
            h("button", { type: "button", class: can("send") ? "btn quiet" : "btn", disabled: state.busy, onClick: () => { state.approvalRefusing = a.id; render(); } }, t("Refuse")),
            can("send") && h("button", { type: "button", class: "btn", disabled: state.busy, onClick: () => decide(a, "approve") }, t("Approve and send"))),
        ])));
}

export { approvalPage, approvalsPane, loadApproval, loadApprovals };
