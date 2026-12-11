import { describe } from "./agents.js";
import { API, api, clock, dayLabel, enc, h, icon, state, toast } from "./core.js";
import { t } from "./i18n.js";
import { render } from "./main.js";

// ── the full log: #/log/<filters as a query string> ─────────────────────────
// The filters live in the address, so a link from an agent's page lands
// already filtered. Subjects are read from the mailbox for the rows on screen
// and kept in memory only while the page is open.

const FILTERS = ["who", "agent", "mailbox", "action", "outcome", "period", "from", "to"];
const PERIODS = ["today", "7", "30", "all", "custom"];

function readFilters() {
  const q = new URLSearchParams(location.hash.replace(/^#\/log\/?/, ""));
  const f = Object.fromEntries(FILTERS.map((k) => [k, q.get(k) || ""]));
  if (!PERIODS.includes(f.period)) f.period = "30";
  return f;
}

function logHref(f) {
  const q = new URLSearchParams();
  for (const k of FILTERS) if (f[k] && !(k === "period" && f[k] === "30")) q.set(k, f[k]);
  const s = q.toString();
  return s ? `#/log/${s}` : "#/log";
}

const startOfDay = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate());

// The filters as the API takes them: the period becomes since/until in the
// device's own calendar.
function apiQuery(f) {
  const q = new URLSearchParams();
  const who = f.agent === "@person" ? "person" : f.agent ? "agents" : f.who || "agents";
  q.set("who", who);
  if (f.agent && f.agent !== "@person") q.set("agent", f.agent);
  for (const k of ["mailbox", "action", "outcome"]) if (f[k]) q.set(k, f[k]);
  const today = startOfDay(new Date());
  if (f.period === "today") q.set("since", today.toISOString());
  if (f.period === "7" || f.period === "30") q.set("since", new Date(today - (Number(f.period) - 1) * 86400000).toISOString());
  if (f.period === "custom") {
    if (f.from) q.set("since", new Date(`${f.from}T00:00:00`).toISOString());
    if (f.to) q.set("until", new Date(new Date(`${f.to}T00:00:00`).getTime() + 86400000).toISOString());
  }
  return q;
}

async function loadLog(more = false) {
  const f = readFilters();
  const key = logHref(f);
  if (!more || state.log?.key !== key) state.log = { key, entries: null, next: null, subjects: {}, meta: state.log?.meta };
  const log = state.log;
  render();
  const q = apiQuery(f);
  if (more && log.next) q.set("before_id", log.next);
  const r = await api(`/log?${q}`);
  if (state.log !== log) return;  // the filters changed meanwhile
  log.entries = more ? [...(log.entries || []), ...r.entries] : r.entries;
  log.next = r.next_before;
  log.meta = { agents: r.agents, mailboxes: r.mailboxes };
  log.loadingMore = false;
  render();
  loadSubjects(log, r.entries);
}

// Which message an entry points at: the one read or changed, or the copy of a
// sent email in Sent (looked up by its Message-ID).
function target(e) {
  if (!e.mailbox_name) return null;
  if (e.action === "send" && e.outcome === "ok" && e.message_id) return { mailbox: e.mailbox_name, message_id: e.message_id };
  // A message moved to the trash or the archive is no longer at that UID.
  if (e.uid && /^\d+$/.test(String(e.uid)) && e.outcome !== "denied" && !["delete_message", "archive"].includes(e.action)) {
    return { mailbox: e.mailbox_name, uid: String(e.uid), folder: e.folder || null };
  }
  return null;
}

async function loadSubjects(log, entries) {
  const items = entries.map((e) => [e, target(e)]).filter(([, x]) => x).map(([e, x]) => ({ key: String(e.id), ...x }));
  if (!items.length) return;
  try {
    const r = await api("/log/subjects", { method: "POST", body: { items: items.slice(0, 100) } });
    Object.assign(log.subjects, r.found);
  } catch {
    return;  // the log reads fine without subjects
  }
  if (state.log === log) render();
}

function setFilter(k, v) {
  const f = readFilters();
  f[k] = v;
  if (k === "period" && v !== "custom") { f.from = ""; f.to = ""; }
  location.hash = logHref(f);
}

function select(id, label, value, options, onChange) {
  return h("div", { class: "field" }, h("label", { for: id }, label),
    h("select", { id, onChange: (e) => onChange(e.target.value) },
      options.map(([v, l]) => h("option", { value: v, selected: v === value ? true : null }, l))));
}

function filtersBox(f, meta) {
  const agents = meta?.agents || [];
  const boxes = meta?.mailboxes || [];
  const whoValue = f.agent || (f.who === "all" ? "@all" : "");
  return h("div", { class: "plain log-filters" },
    select("log-who", t("Who"), whoValue, [
      ["", t("All agents")], ["@all", t("Agents and you")], ["@person", t("You, in this app")],
      ...agents.map((a) => [a, a])],
    (v) => { const g = readFilters(); g.agent = v.startsWith("@") && v !== "@person" ? "" : v; g.who = v === "@all" ? "all" : ""; location.hash = logHref(g); }),
    select("log-box", t("Mailbox"), f.mailbox, [["", t("All mailboxes")], ...boxes.map((m) => [m.name, m.address])], (v) => setFilter("mailbox", v)),
    select("log-action", t("Action"), f.action, [
      ["", t("Everything")], ["read", t("Reads")], ["list", t("Inbox listings")], ["mark", t("Marks and stars")],
      ["delete", t("Moves to the trash")], ["send", t("Sends")], ["manage", t("Approvals and settings")]], (v) => setFilter("action", v)),
    select("log-outcome", t("Result"), f.outcome, [
      ["", t("Any")], ["ok", t("Done")], ["denied", t("Blocked")], ["error", t("Failed")],
      ["pending", t("Waiting for approval")], ["rejected", t("Refused")], ["expired", t("Expired")]], (v) => setFilter("outcome", v)),
    select("log-period", t("Period"), f.period, [
      ["today", t("Today")], ["7", t("Last 7 days")], ["30", t("Last 30 days")], ["all", t("Everything kept (180 days)")], ["custom", t("Pick dates")]],
    (v) => setFilter("period", v)),
    f.period === "custom" && h("div", { class: "field" }, h("label", { for: "log-from" }, t("Since")),
      h("input", { id: "log-from", type: "date", value: f.from, onChange: (e) => setFilter("from", e.target.value) })),
    f.period === "custom" && h("div", { class: "field" }, h("label", { for: "log-to" }, t("Until")),
      h("input", { id: "log-to", type: "date", value: f.to, onChange: (e) => setFilter("to", e.target.value) })));
}

function messageHref(e, found) {
  if (e.action === "send" && e.outcome === "pending" && e.pending_id) return `#/approvals/${enc(e.pending_id)}`;
  if (!found) return null;
  return `#/m/${enc(e.mailbox_name)}/${enc(found.uid)}/${enc(found.folder)}`;
}

function logRow(e, subjects) {
  // The person's own entries carry their name, like an agent's.
  const [what, detail] = describe(e);
  const kind = e.outcome === "denied" ? "denied" : e.action === "send" && e.outcome === "ok" ? "sent" : "";
  const found = subjects[String(e.id)];
  const href = messageHref(e, found);
  return h(href ? "a" : "div", { class: `event ${kind}`, href },
    h("span", { class: "mono time" }, clock(new Date(e.ts))),
    h("div", { class: "ev-body" },
      h("span", { class: "what" }, what),
      found?.subject !== undefined && h("span", { class: "ev-subject" }, found.subject || t("(no subject)")),
      detail && h("span", { class: "ev-detail" }, detail),
      e.mailbox && h("span", { class: "mono" }, e.mailbox)));
}

function logPane() {
  const f = readFilters();
  const log = state.log;
  const entries = log?.entries;
  const q = apiQuery(f);
  const groups = [];
  for (const e of entries || []) {
    const label = dayLabel(e.ts);
    if (!groups.length || groups[groups.length - 1].label !== label) groups.push({ label, items: [] });
    groups[groups.length - 1].items.push(e);
  }
  const more = async () => {
    log.loadingMore = true;
    render();
    try { await loadLog(true); } catch (err) { log.loadingMore = false; toast(err.message); }
  };
  return h("section", { class: "pane pane-detail", "aria-label": t("Log") },
    h("div", { class: "detail-bar" }, h("a", { class: "back", href: "#/agents" }, icon("back"), t("Agents"))),
    h("header", { class: "hdr" },
      h("div", { class: "hdr-title" }, h("div", {},
        h("h1", { class: "title" }, t("Log")),
        h("div", { class: "sub" }, t("Every call, kept 180 days. Subjects are read from the mailbox, never stored."))))),
    h("div", { class: "scroll padded", "data-key": "log" },
      filtersBox(f, log?.meta),
      h("div", { class: "log-export" },
        h("span", { class: "detail" }, t("Export these entries")),
        h("a", { class: "btn quiet small", href: `${API}/log/export?format=csv&${q}`, download: "" }, "CSV"),
        h("a", { class: "btn quiet small", href: `${API}/log/export?format=json&${q}`, download: "" }, "JSON")),
      h("div", { class: "plain" },
        entries == null ? h("div", { class: "empty" }, t("Loading…")) :
        !entries.length ? h("div", { class: "empty" }, t("Nothing in this period.")) :
        groups.map((g) => [h("h2", { class: "day" }, g.label), g.items.map((e) => logRow(e, log.subjects))])),
      log?.next && h("div", { class: "log-more" },
        h("button", { type: "button", class: "btn quiet small", disabled: log.loadingMore, onClick: more }, t("Load more")))));
}

export { loadLog, logHref, logPane };
