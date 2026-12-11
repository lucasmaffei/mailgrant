import { loadAdmin, revealBox, sensitive } from "./admin.js";
import { api, clock, dayLabel, enc, h, icon, scopeWord, state, toast, when } from "./core.js";
import { refreshCounts } from "./data.js";
import { lang, t, tn } from "./i18n.js";
import { menuButton } from "./list.js";
import { logHref } from "./log.js";
import { render } from "./main.js";

// ── what an agent did, in words ─────────────────────────────────────────────

function describe(e) {
  const to = (e.to || []).join(", ");
  if (e.outcome === "denied") {
    const action = { delete_message: t("Not allowed to delete."), send: t("Not allowed to send."), mark_seen: t("Not allowed to mark messages."),
      approve_send: t("Approving sends the email, and there is no permission to send.") }[e.action];
    const why = {
      not_found: t("Tried to use a mailbox outside its permission."),
      from_address: t("Tried to send with a sender that isn't this mailbox's."),
      invalid: t("The email had an address or a header that can't go out; it didn't wait for approval."),
      no_approval_queue: t("Its email needs approval and the app that approves it wasn't running; nothing was sent."),
      too_many_pending: t("Too many of its emails were already waiting for approval."),
    }[e.reason];
    return [t("{agent} was blocked", { agent: e.agent }),
      why ? why :
      action || t("Not allowed to {action}.", { action: e.action })];
  }
  if (e.outcome === "error") return [t("{agent}: {action} failed", { agent: e.agent, action: e.action }), t("The mail server refused.")];
  if (e.action === "send" && e.outcome === "pending") return [t("{agent} asked to send an email", { agent: e.agent }), to ? t("To {who}. Waiting for your approval.", { who: to }) : t("Waiting for your approval.")];
  if (e.action === "send" && e.outcome === "rejected") return [t("{agent}'s email was not sent", { agent: e.agent }),
    e.reason === "grant_changed" ? t("Its permissions changed before the approval.") : t("You refused it.")];
  if (e.action === "send" && e.outcome === "expired") return [t("{agent}'s email was not sent", { agent: e.agent }), t("Nobody approved it in time.")];
  if (e.action === "send") return [t("{agent} sent an email", { agent: e.agent }), to ? t("To {who}.", { who: to }) : ""];
  if (e.action === "get_message") return [t("{agent} read a message", { agent: e.agent }), ""];
  if (e.action === "mark_seen") return [t("{agent} marked it as read", { agent: e.agent }), ""];
  if (e.action === "delete_message") return [t("{agent} moved it to the trash", { agent: e.agent }), e.moved_to ? t("Folder {folder}.", { folder: e.moved_to }) : ""];
  const plain = {
    search: t("{agent} searched the mailbox", { agent: e.agent }),
    inbox: t("{agent} listed the inbox", { agent: e.agent }),
    list_messages: t("{agent} listed messages", { agent: e.agent }),
    list_folders: t("{agent} listed the folders", { agent: e.agent }),
    flag: t("{agent} changed a star", { agent: e.agent }),
    archive: t("{agent} archived it", { agent: e.agent }),
    approve_send: t("{agent} approved an email", { agent: e.agent }),
    reject_send: t("{agent} refused an email", { agent: e.agent }),
    log_export: t("{agent} exported the log", { agent: e.agent }),
  }[e.action];
  if (plain) return [plain, ""];
  if (e.action.startsWith("manage_")) return [t("{agent} changed the settings", { agent: e.agent }), e.target || ""];
  return [`${e.agent}: ${e.action}`, ""];
}

// ── data ────────────────────────────────────────────────────────────────────

async function loadAgents() {
  refreshCounts();  // the waiting sends may have changed since the app opened
  const [act, agents] = await Promise.all([api(`/activity?kind=${state.actKind}`), api("/agents")]);
  state.activity = act.events;
  state.agents = agents;
  render();
}

async function loadAgent(name) {
  if (state.agentPage?.name !== name) state.agentPage = null;
  render();
  const tz = -new Date().getTimezoneOffset();
  const [detail] = await Promise.all([api(`/agents/${enc(name)}?days=30&tz=${tz}`), state.me.manage ? loadAdmin() : null]);
  state.agentPage = detail;
  render();
}

// ── how long since an agent called ──────────────────────────────────────────

function lastCall(a) {
  if (!a.last_seen) return t("No use recorded");
  const at = new Date(a.last_seen);
  const day = when(a.last_seen, { withTime: true });
  return `${day.includes(clock(at)) ? day : `${day} ${clock(at)}`}${a.last_via ? ` · ${a.last_via.toUpperCase()}` : ""}`;
}

function lastUse(a) {
  return a.last_seen ? t("Last used {when}", { when: lastCall(a) }) : t("No use recorded");
}

function flags(a) {
  return [
    !a.enabled && h("span", { class: "flag" }, t("revoked")),
    a.enabled && a.stale && h("span", { class: "flag warn" },
      a.idle_days === null ? t("never used") : tn(a.idle_days, "idle for {n} day", "idle for {n} days")),
    a.pending > 0 && h("a", { class: "flag accent", href: "#/approvals" }, tn(a.pending, "{n} waiting", "{n} waiting")),
  ];
}

const scopeText = (scopes) => ["read", "mark", "send", "delete"].filter((s) => scopes.includes(s)).map(scopeWord).join(", ");
const boxText = (boxes) => (boxes === "*" ? t("all mailboxes") : tn(boxes.length, "{n} mailbox", "{n} mailboxes"));

// ── the list: every agent, then what they did lately ────────────────────────

// dated: the row stands alone (not under a day heading), so it carries its day too.
function eventRow(e, dated = false) {
  const [what, detail] = describe(e);
  const kind = e.outcome === "denied" ? "denied" : e.action === "send" ? "sent" : "";
  const link = e.action === "get_message" && e.outcome === "ok" && e.uid && e.mailbox_name;
  return h(link ? "a" : "div", { class: `event ${kind}`, href: link ? `#/m/${encodeURIComponent(e.mailbox_name)}/${encodeURIComponent(e.uid)}` : null },
    h("span", { class: dated ? "mono time dated" : "mono time" }, dated && dayLabel(e.ts) !== dayLabel(new Date().toISOString()) ?
      `${when(e.ts)} ${clock(new Date(e.ts))}` : clock(new Date(e.ts))),
    h("div", { class: "ev-body" },
      h("span", { class: "what" }, what), detail && h("span", { class: "ev-detail" }, detail),
      e.mailbox && h("span", { class: "mono" }, e.mailbox)));
}

function byDay(events) {
  const groups = [];
  for (const e of events) {
    const label = dayLabel(e.ts);
    if (!groups.length || groups[groups.length - 1].label !== label) groups.push({ label, items: [] });
    groups[groups.length - 1].items.push(e);
  }
  return groups.map((g) => [h("h2", { class: "day" }, g.label), g.items.map((e) => eventRow(e))]);
}

function agentsPane() {
  const kinds = [["all", t("Everything")], ["sent", t("Sends")], ["denied", t("Blocked")]];
  const events = state.activity || [];
  const list = state.agents?.agents;
  return h("section", { class: "pane pane-detail", "aria-label": t("Agents") },
    h("header", { class: "hdr" },
      h("div", { class: "hdr-title" }, menuButton(), h("div", {}, h("h1", { class: "title" }, t("Agents")), h("div", { class: "sub" }, t("Who holds a token, and what each one did"))))),
    h("div", { class: "scroll padded", "data-key": "agents" },
      state.pendingApprovals > 0 && h("a", { class: "callout accent", href: "#/approvals" },
        tn(state.pendingApprovals, "{n} email waits for your approval", "{n} emails wait for your approval")),
      h("div", { class: "plain" },
        list === undefined ? h("div", { class: "empty" }, t("Loading…")) :
        !list.length ? h("div", { class: "item" }, h("span", { class: "detail" }, t("No agents yet."))) :
        list.map((a) => h("a", { class: "item link-item", href: `#/agents/${enc(a.name)}` },
          h("span", { class: "grow" },
            h("span", { class: "medium" }, a.name),
            h("span", { class: "detail" }, `${lastUse(a)} · ${scopeText(a.scopes)} · ${boxText(a.mailboxes)}`)),
          h("span", { class: "flags" }, flags(a)),
          icon("chevron"))),
        h("a", { class: "item link-item", href: "#/log" },
          h("span", { class: "grow" }, h("span", {}, t("Full log")), h("span", { class: "detail" }, t("Filter by agent, mailbox, action and period; export it"))),
          icon("chevron"))),
      h("section", { class: "section" },
        h("div", { class: "section-head" },
          h("h2", {}, t("Recent activity")),
          h("div", { class: "seg", role: "group", "aria-label": t("Filter") }, kinds.map(([k, label]) =>
            h("button", { type: "button", class: "chip", "aria-pressed": state.actKind === k ? "true" : "false",
              onClick: () => { state.actKind = k; loadAgents(); } }, label)))),
        h("div", { class: "plain" },
          state.activity === null ? h("div", { class: "empty" }, t("Loading…")) :
          !events.length ? h("div", { class: "empty" }, t("No activity yet.")) : byDay(events)))));
}

// ── one agent ───────────────────────────────────────────────────────────────

const SVG = "http://www.w3.org/2000/svg";
function svg(tag, attrs = {}, ...kids) {
  const el = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  kids.forEach((k) => el.append(k));
  return el;
}

const shortDay = (iso) => new Date(`${iso}T12:00:00`).toLocaleDateString(lang, { day: "numeric", month: "short" });

// Stacked bars, one per day: reads in a quiet tone, sends in the accent (they
// are the action that matters), everything else fainter; a refusal puts a
// mark on top of its day's bar. Drawn with SVG attributes: the CSP allows no inline style.
function volumeChart(series) {
  const slot = 10, bar = 7, top = 8, height = 100;
  const max = Math.max(1, ...series.map((d) => d.read + d.sent + d.other));
  const scale = (n) => (n / max) * (height - top);
  const days = series.map((d, i) => {
    const x = i * slot + (slot - bar) / 2;
    let y = height;
    const part = (n, cls) => {
      if (!n) return null;
      const hgt = Math.max(1.5, scale(n));
      y -= hgt;
      return svg("rect", { x, y, width: bar, height: hgt, class: cls });
    };
    const label = t("{day}: {read} read, {sent} sent, {other} other, {denied} blocked",
      { day: shortDay(d.day), read: d.read, sent: d.sent, other: d.other, denied: d.denied });
    const bars = [part(d.read, "vc-read"), part(d.other, "vc-other"), part(d.sent, "vc-sent")];
    return svg("g", {}, svg("title", {}, label),
      svg("rect", { x: i * slot, y: 0, width: slot, height, class: "vc-hit" }), ...bars,
      d.denied ? svg("rect", { x, y: Math.max(0, y - 6), width: bar, height: 4, rx: 1, class: "vc-denied" }) : null);
  });
  const total = (k) => series.reduce((n, d) => n + d[k], 0);
  return h("div", { class: "chart" },
    svg("svg", { viewBox: `0 0 ${series.length * slot} ${height}`, preserveAspectRatio: "none", role: "img",
      "aria-label": t("Calls per day over {n} days: {read} reads, {sent} sends, {denied} blocked",
        { n: series.length, read: total("read"), sent: total("sent"), denied: total("denied") }) },
      svg("line", { x1: 0, y1: height - 0.5, x2: series.length * slot, y2: height - 0.5, class: "vc-base" }), ...days),
    h("div", { class: "chart-axis mono" }, h("span", {}, shortDay(series[0].day)), h("span", {}, shortDay(series[series.length - 1].day))),
    h("div", { class: "legend" },
      h("span", {}, h("i", { class: "lg-read" }), t("Reads"), h("b", { class: "mono" }, total("read"))),
      h("span", {}, h("i", { class: "lg-sent" }), t("Sends"), h("b", { class: "mono" }, total("sent"))),
      h("span", {}, h("i", { class: "lg-other" }), t("Other"), h("b", { class: "mono" }, total("other"))),
      h("span", {}, h("i", { class: "lg-denied" }), t("Blocked"), h("b", { class: "mono" }, total("denied")))));
}

function adminAgent(name) {
  return state.me.manage ? state.admin?.agents.find((x) => x.name === name) : null;
}

async function agentAction(fn) {
  state.busy = true;
  render();
  try {
    await fn();
  } catch (e) {
    toast(e.message);
  } finally {
    state.busy = false;
    render();
  }
}

function toggleApproval(a) {
  const x = adminAgent(a.name);
  return agentAction(async () => {
    await sensitive(`/admin/agents/${enc(a.name)}`, { method: "PUT", body: {
      description: x.description, mailboxes: x.mailboxes === "*" ? ["*"] : x.mailboxes, scopes: x.scopes,
      send_approval: !x.send_approval } });
    toast(x.send_approval ? t("{agent} sends at once again.", { agent: a.name }) : t("{agent}'s mail now waits for your approval.", { agent: a.name }));
    await loadAgent(a.name);
  });
}

function rotate(a) {
  const p = state.agentPage;
  if (!p.confirmRotate) { p.confirmRotate = true; return render(); }
  return agentAction(async () => {
    const r = await sensitive(`/admin/agents/${enc(a.name)}/token`, { method: "POST" });
    state.reveal = { ...r, agent: a.name, created: false };
    await loadAgent(a.name);
  });
}

function revoke(a) {
  const p = state.agentPage;
  if (!p.confirmRevoke) { p.confirmRevoke = true; return render(); }
  return agentAction(async () => {
    await sensitive(`/admin/agents/${enc(a.name)}/revoke`, { method: "POST" });
    state.reveal = null;
    toast(t("{agent}'s token no longer works.", { agent: a.name }));
    await loadAgent(a.name);
  });
}

function agentPage() {
  const name = decodeURIComponent(location.hash.split("/")[2] || "");
  const a = state.agentPage;
  const back = h("div", { class: "detail-bar" }, h("a", { class: "back", href: "#/agents" }, icon("back"), t("Agents")));
  if (!a || a.name !== name) {
    return h("section", { class: "pane pane-detail", "aria-label": name }, back, h("div", { class: "empty" }, t("Loading…")));
  }
  const manage = state.me.manage && adminAgent(a.name);
  const reveal = state.reveal?.agent === a.name ? state.reveal : null;
  return h("section", { class: "pane pane-detail", "aria-label": a.name },
    back,
    h("header", { class: "hdr" },
      h("div", { class: "hdr-title" }, h("div", {},
        h("h1", { class: "title" }, a.name),
        a.description && h("div", { class: "sub" }, a.description)))),
    h("div", { class: "scroll padded", "data-key": `agent:${a.name}` },
      !a.enabled ? h("p", { class: "callout" }, t("Revoked: its token no longer works. Create a new token to bring it back.")) :
      a.stale && h("p", { class: "callout warn" }, a.idle_days === null ?
        t("No call recorded from this agent. If nobody uses it any more, revoke its token.") :
        tn(a.idle_days, "No call for {n} day. If nobody uses it any more, revoke its token.", "No call for {n} days. If nobody uses it any more, revoke its token.")),
      a.pending > 0 && h("a", { class: "callout accent", href: "#/approvals" },
        tn(a.pending, "{n} email waits for your approval", "{n} emails wait for your approval")),
      reveal && h("section", { class: "section first" }, revealBox(reveal)),
      h("div", { class: "plain facts" },
        h("div", { class: "item" }, h("span", { class: "grow" }, h("span", {}, t("Last call")), h("span", { class: "detail" }, lastCall(a)))),
        h("div", { class: "item" }, h("span", { class: "grow" }, h("span", {}, t("Can")), h("span", { class: "detail" }, scopeText(a.scopes)))),
        h("div", { class: "item" }, h("span", { class: "grow" }, h("span", {}, t("In the mailboxes")),
          a.mailboxes === "*" ? h("span", { class: "detail" }, t("all mailboxes, including ones added later")) :
            h("span", { class: "detail mono" }, a.mailboxes.join(", ")))),
        h("a", { class: "item link-item", href: logHref({ agent: a.name, period: "30" }) },
          h("span", { class: "grow" }, h("span", {}, t("See in the log"))), icon("chevron")),
        manage && h("a", { class: "item link-item", href: `#/settings/agent/${enc(a.name)}` },
          h("span", { class: "grow" }, h("span", {}, t("Change permissions"))), icon("chevron"))),
      h("section", { class: "section" },
        h("h2", {}, t("Last 30 days")),
        volumeChart(a.series),
        a.lists > 0 && h("p", { class: "note tight" }, tn(a.lists, "Plus {n} inbox listing, not drawn.", "Plus {n} inbox listings, not drawn."))),
      h("section", { class: "section" },
        h("h2", {}, t("Blocked lately")),
        h("div", { class: "plain" }, a.denials.length ? a.denials.map((e) => eventRow(e, true)) :
          h("div", { class: "item" }, h("span", { class: "detail" }, t("Nothing blocked."))))),
      h("section", { class: "section" },
        h("h2", {}, t("Sending")),
        h("div", { class: "plain" },
          h("div", { class: "item" },
            h("span", { class: "grow" },
              h("span", {}, t("Send with your approval")),
              h("span", { class: "detail" }, a.send_approval ?
                t("Its mail waits until you approve it here; it gets an id to check on.") :
                t("Off: its mail goes out at once. A client that expects the email to leave right away breaks if you turn this on."))),
            manage ? h("button", { type: "button", class: "switch", role: "switch", "aria-checked": a.send_approval ? "true" : "false",
              "aria-label": t("Send with your approval"), disabled: state.busy || !a.enabled, onClick: () => toggleApproval(a) }) :
              h("span", { class: "mono" }, a.send_approval ? t("on") : t("off"))))),
      h("section", { class: "section" },
        h("h2", {}, t("Token")),
        h("p", { class: "note tight" }, a.token_created_at ?
          t("Created {date}.", { date: new Date(a.token_created_at).toLocaleString(lang, { dateStyle: "short", timeStyle: "short" }) }) :
          t("Came from the config.")),
        manage ? h("div", { class: "plain" },
          h("div", { class: "item" }, h("button", { class: `btn quiet small bare${a.confirmRotate ? " danger" : ""}`, disabled: state.busy, onClick: () => rotate(a) },
            a.confirmRotate ? t("The current token will stop working. Tap again") : t("Create a new token"))),
          a.enabled && h("div", { class: "item" }, h("button", { class: `btn quiet small bare${a.confirmRevoke ? " danger" : ""}`, disabled: state.busy, onClick: () => revoke(a) },
            a.confirmRevoke ? t("Stop {agent}'s token now? Tap again", { agent: a.name }) : t("Revoke token")))) :
          h("p", { class: "note tight" }, t("Agent permissions live in the server's config.")))));
}

export { agentsPane, agentPage, describe, eventRow, loadAgents, loadAgent };
