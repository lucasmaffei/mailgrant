import { assertionJSON } from "./auth.js";
import { api, b64urlToBytes, enc, go, h, route, state, toast } from "./core.js";
import { refreshCounts } from "./data.js";
import { lang, t, tn } from "./i18n.js";
import { render } from "./main.js";

// ── managing mailboxes and agents (web.manage) ─────────────────────────────

// Changes ask for the passkey again: the server answers 403 "confirm" until
// a fresh check, and the call is retried once after it.
async function confirmPasskey() {
  const { challenge_id, options } = await api("/auth/confirm/options", { method: "POST" });
  const cred = await navigator.credentials.get({
    publicKey: {
      ...options,
      challenge: b64urlToBytes(options.challenge),
      allowCredentials: (options.allowCredentials || []).map((c) => ({ ...c, id: b64urlToBytes(c.id) })),
    },
  });
  await api("/auth/confirm/verify", { method: "POST", body: { challenge_id, credential: assertionJSON(cred) } });
}

async function sensitive(path, opts) {
  try {
    return await api(path, opts);
  } catch (e) {
    if (e.status !== 403 || e.message !== "confirm") throw e;
    try {
      await confirmPasskey();
    } catch (err) {
      throw new Error(err.name === "NotAllowedError" ? t("Confirmation cancelled.") : err.message);
    }
    return api(path, opts);
  }
}

async function loadAdmin() {
  const [boxes, agents] = await Promise.all([api("/admin/mailboxes"), api("/admin/agents")]);
  state.admin = { ...boxes, ...agents };
}

const SCOPES = ["read", "mark", "delete", "send"];
const scopeInfo = () => [
  ["read", t("scope|Read"), t("List, search and open messages.")],
  ["mark", t("scope|Mark"), t("Mark as read or unread.")],
  ["delete", t("scope|Delete"), t("Move to the trash. Never erases for good.")],
  ["send", t("scope|Send"), t("Write and reply from the allowed mailboxes.")],
];

const slug = (email) => {
  const [local, domain = ""] = (email || "").toLowerCase().split("@");
  return [local, domain.split(".")[0]].filter(Boolean).join("-").replace(/[^a-z0-9_-]/g, "-").replace(/-+/g, "-");
};

function mailboxForm(name) {
  const a = state.admin;
  const m = name === "new" ? null : a.mailboxes.find((x) => x.name === name);
  if (name !== "new" && !m) throw new Error(t("Mailbox not found."));
  const s = a.suggested || { imap: { host: "", port: 993, tls: "ssl" }, smtp: { host: "", port: 465, tls: "ssl" } };
  const from = m?.smtp?.from_address || "";
  const display = (/^(.*?)\s*<[^>]+>$/.exec(from) || [])[1]?.replace(/^"|"$/g, "") || "";
  return {
    kind: "mailbox", key: `mailbox:${name}`, isNew: !m, existing: m,
    name: m?.name || "", nameTouched: false, description: m?.description || "",
    email: m?.address || "", password: "", display,
    imapOn: m ? !!m.imap : true, smtpOn: m ? !!m.smtp : true,
    imap: { host: m?.imap?.host ?? s.imap.host, port: m?.imap?.port ?? s.imap.port, tls: m?.imap?.tls ?? s.imap.tls },
    smtp: { host: m?.smtp?.host ?? s.smtp.host, port: m?.smtp?.port ?? s.smtp.port, tls: m?.smtp?.tls ?? s.smtp.tls },
    sameLogin: !m || !m.smtp || !m.imap || m.smtp.username === m.imap.username,
    smtpUser: m?.smtp?.username || "", smtpPassword: "",
    saveCopy: m ? m.smtp?.save_copy_to || "" : "Sent",
    copyNote: null,
    test: null,
  };
}

function mailboxPayload(f) {
  const old = f.existing || {};
  const strip = (p) => { if (!p) return {}; const { has_password, ...rest } = p; return rest; };
  const imap = f.imapOn ? { ...strip(old.imap), host: f.imap.host.trim(), port: Number(f.imap.port), tls: f.imap.tls,
    username: f.email.trim(), password: f.password } : null;
  const smtp = f.smtpOn ? { ...strip(old.smtp), host: f.smtp.host.trim(), port: Number(f.smtp.port), tls: f.smtp.tls,
    username: f.sameLogin ? f.email.trim() : f.smtpUser.trim(), password: f.sameLogin ? f.password : f.smtpPassword,
    from_address: f.display.trim() ? `${f.display.trim()} <${f.email.trim()}>` : f.email.trim(),
    save_copy_to: f.imapOn && f.saveCopy.trim() ? f.saveCopy.trim() : null } : null;
  return { name: f.name.trim(), description: f.description.trim(), imap, smtp };
}

function agentForm(name) {
  const a = name === "new" ? null : state.admin.agents.find((x) => x.name === name);
  if (name !== "new" && !a) throw new Error(t("Agent not found."));
  return {
    kind: "agent", key: `agent:${name}`, isNew: !a, existing: a,
    name: a?.name || "", description: a?.description || "",
    all: a ? a.mailboxes === "*" : false,
    boxes: new Set(a && a.mailboxes !== "*" ? a.mailboxes : []),
    scopes: new Set(a ? a.scopes : ["read"]),
    approval: !!a?.send_approval,
  };
}

async function openForm(kind, name) {
  if (state.form?.key === `${kind}:${name}`) return render();
  state.form = null;
  // A token just shown after creating the agent stays on its page.
  if (state.reveal?.agent !== name) state.reveal = null;
  render();
  await loadAdmin();
  state.form = kind === "mailbox" ? mailboxForm(name) : agentForm(name);
  render();
}

async function runForm(fn) {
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

function saveMailbox() {
  const f = state.form;
  return runForm(async () => {
    const body = mailboxPayload(f);
    const m = f.isNew
      ? await sensitive("/admin/mailboxes", { method: "POST", body })
      : await sensitive(`/admin/mailboxes/${enc(f.existing.name)}`, { method: "PUT", body });
    toast(f.isNew ? t("Mailbox added.") : t("Mailbox saved."));
    state.form = null;
    state.me = await api("/me");
    refreshCounts();
    go(f.isNew ? `/settings/mailbox/${enc(m.name)}` : "/settings/mailboxes");
  });
}

function testMailbox() {
  const f = state.form;
  return runForm(async () => {
    const body = mailboxPayload(f);
    f.test = await api("/admin/mailboxes/test", { method: "POST", body: { ...body, name: f.existing?.name } });
    checkCopyFolder(f);
  });
}

// "Sent" is only a guess: many servers call it "Sent Items" or "INBOX.Sent", and
// a copy to a folder that doesn't exist fails on every send. Saving refuses it
// too; here the test fixes it before then.
function checkCopyFolder(f) {
  f.copyNote = null;
  const imap = f.test?.imap;
  const copy = f.saveCopy.trim();
  if (!imap?.ok || !f.imapOn || !f.smtpOn || !copy || imap.folders.includes(copy)) return;
  if (imap.sent_folder) {
    f.saveCopy = imap.sent_folder;
    f.copyNote = { ok: true, text: t("There's no folder “{old}” here: changed to “{folder}”.", { old: copy, folder: imap.sent_folder }) };
  } else {
    f.copyNote = { ok: false, text: t("This mailbox has no folder “{folder}”, so sent mail can't be copied there.", { folder: copy }) };
  }
}

function deleteMailbox() {
  const f = state.form;
  if (!f.confirmDelete) { f.confirmDelete = true; return render(); }
  return runForm(async () => {
    await sensitive(`/admin/mailboxes/${enc(f.existing.name)}`, { method: "DELETE" });
    toast(t("Mailbox removed from mailgrant. The email stays on the server."));
    state.form = null;
    state.me = await api("/me");
    go("/settings/mailboxes");
  });
}

function agentPayload(f) {
  const body = { name: f.name.trim(), description: f.description.trim(),
    mailboxes: f.all ? ["*"] : [...f.boxes], scopes: SCOPES.filter((s) => f.scopes.has(s)) };
  // Sent only when this form changed it: a form opened before the switch on the
  // agent's page was flipped must not quietly turn the approval back off.
  const approval = f.approval && f.scopes.has("send");
  if (f.isNew || approval !== !!f.existing?.send_approval) body.send_approval = approval;
  return body;
}

function saveAgent() {
  const f = state.form;
  if (!f.all && !f.boxes.size) return toast(t("Choose at least one mailbox."));
  if (!f.scopes.size) return toast(t("Choose at least one permission."));
  return runForm(async () => {
    const body = agentPayload(f);
    if (f.isNew) {
      const r = await sensitive("/admin/agents", { method: "POST", body });
      state.reveal = { ...r, agent: r.agent.name, created: true };
      state.form = null;
      state.agents = null;
      go(`/settings/agent/${enc(r.agent.name)}`);
    } else {
      await sensitive(`/admin/agents/${enc(f.existing.name)}`, { method: "PUT", body });
      toast(t("Permissions saved. They apply from now on."));
      state.form = null;
      state.agents = null;
      go("/settings/agents");
    }
  });
}

function rotateToken() {
  const f = state.form;
  if (!f.confirmRotate) { f.confirmRotate = true; return render(); }
  return runForm(async () => {
    const r = await sensitive(`/admin/agents/${enc(f.existing.name)}/token`, { method: "POST" });
    state.reveal = { ...r, agent: f.existing.name, created: false };
    f.confirmRotate = false;
    await loadAdmin();
  });
}

function deleteAgent() {
  const f = state.form;
  if (!f.confirmDelete) { f.confirmDelete = true; return render(); }
  return runForm(async () => {
    await sensitive(`/admin/agents/${enc(f.existing.name)}`, { method: "DELETE" });
    toast(t("{agent} no longer has access to anything.", { agent: f.existing.name }));
    state.form = null;
    state.agents = null;
    go("/settings/agents");
  });
}

async function exportConfig() {
  try {
    await sensitive("/admin/export", { method: "GET", raw: true });
  } catch (e) {
    return toast(e.message);
  }
}

function snippet(r) {
  return JSON.stringify({ mcpServers: { mailgrant: { url: r.mcp_url, headers: { Authorization: `Bearer ${r.token}` } } } }, null, 2);
}

const copy = (text, done) => navigator.clipboard?.writeText(text).then(() => toast(done)).catch(() => toast(t("Couldn't copy.")));

function revealBox(r) {
  return h("div", { class: "box reveal" },
    h("strong", { class: "medium" }, r.created ? t("Token for {agent}", { agent: r.agent }) : t("New token for {agent}", { agent: r.agent })),
    h("span", {}, r.created ? t("Save it now: it won't be shown again.") :
      t("The previous token stopped working. Change it in the agent now; this one won't be shown again.")),
    h("code", { class: "link" }, r.token),
    h("div", { class: "btn-row" },
      h("button", { class: "btn small", onClick: () => copy(r.token, t("Token copied.")) }, t("Copy token")),
      h("button", { class: "btn ghost small", onClick: () => copy(snippet(r), t("Configuration copied.")) }, t("Copy MCP configuration"))),
    h("pre", { class: "mcp-snippet" }, snippet(r)));
}

function formField(id, label, value, onInput, extra = {}) {
  return h("div", { class: "field" }, h("label", { for: id }, label),
    h("input", { id, value: value ?? "", onInput, autocapitalize: "off", spellcheck: "false", ...extra }));
}

function tlsSelect(id, value, onChange) {
  return h("select", { id, onChange }, [["ssl", "SSL/TLS"], ["starttls", "STARTTLS"], ["none", t("None (TLS)")]].map(([v, l]) =>
    h("option", { value: v, selected: v === value ? true : null }, l)));
}

function serverRows(prefix, part, f) {
  return [
    formField(`${prefix}-host`, t("Server"), part.host, (e) => { part.host = e.target.value; }),
    h("div", { class: "field" }, h("label", { for: `${prefix}-port` }, t("Port")),
      h("input", { id: `${prefix}-port`, value: part.port, inputmode: "numeric", class: "short", onInput: (e) => { part.port = e.target.value; } }),
      tlsSelect(`${prefix}-tls`, part.tls, (e) => { part.tls = e.target.value; })),
  ];
}

function toggleRow(label, on, onClick, detail) {
  return h("div", { class: "item" }, h("span", { class: "grow" }, h("span", {}, label), detail && h("span", { class: "detail" }, detail)),
    h("button", { type: "button", class: "switch", role: "switch", "aria-checked": on ? "true" : "false", "aria-label": label, onClick }));
}

function formPane(title, body, actions) {
  return h("section", { class: "pane pane-detail", "aria-label": title },
    h("div", { class: "compose-bar" },
      h("a", { class: "btn quiet small", href: route().args[0] === "agent" ? "#/settings/agents" : "#/settings/mailboxes" }, t("Back")),
      h("strong", { class: "bar-title" }, title),
      actions || h("span", { class: "bar-spacer" })),
    h("div", { class: "scroll padded", "data-key": `form:${state.form?.key || state.reveal?.agent}` }, body));
}

function mailboxPane() {
  const f = state.form;
  if (!f) return formPane(t("Mailbox"), h("div", { class: "empty" }, t("Opening…")));
  const set = (k) => (e) => { f[k] = e.target.value; if (k === "email" && f.isNew && !f.nameTouched) { f.name = slug(f.email); const n = document.getElementById("mb-name"); if (n) n.value = f.name; } };
  const th = f.test;
  return formPane(f.isNew ? t("New mailbox") : f.email, [
    h("div", { class: "plain" },
      formField("mb-email", t("Email"), f.email, set("email"), { type: "email", inputmode: "email", disabled: !f.isNew ? true : null }),
      formField("mb-password", t("Password"), f.password, set("password"), { type: "password", autocomplete: "new-password",
        placeholder: f.isNew ? t("Password or app password") : t("Kept (leave empty)") }),
      f.smtpOn && formField("mb-display", t("Name"), f.display, set("display"), { placeholder: t("How recipients see it"), autocapitalize: null, spellcheck: null }),
      f.isNew && formField("mb-name", t("Nickname"), f.name, (e) => { f.name = e.target.value; f.nameTouched = true; }, { placeholder: "contato-empresa" })),
    f.isNew && h("p", { class: "note" }, t("The nickname is how agents refer to the mailbox. It can't change later.")),
    h("section", { class: "section" },
      h("h2", {}, t("Receive (IMAP)")),
      h("div", { class: "plain" },
        toggleRow(t("Read and organize email"), f.imapOn, () => { f.imapOn = !f.imapOn; render(); }),
        f.imapOn && serverRows("imap", f.imap, f))),
    h("section", { class: "section" },
      h("h2", {}, t("Send (SMTP)")),
      h("div", { class: "plain" },
        toggleRow(t("Send email"), f.smtpOn, () => { f.smtpOn = !f.smtpOn; render(); }),
        f.smtpOn && serverRows("smtp", f.smtp, f),
        f.smtpOn && toggleRow(t("Same username and password as IMAP"), f.sameLogin, () => { f.sameLogin = !f.sameLogin; render(); }),
        f.smtpOn && !f.sameLogin && formField("smtp-user", t("Username"), f.smtpUser, set("smtpUser")),
        f.smtpOn && !f.sameLogin && formField("smtp-password", t("Password"), f.smtpPassword, set("smtpPassword"),
          { type: "password", autocomplete: "new-password", placeholder: f.isNew ? "" : t("Kept (leave empty)") }),
        f.smtpOn && f.imapOn && formField("smtp-copy", t("Copy in"), f.saveCopy, set("saveCopy"), { placeholder: "Sent" })),
      f.smtpOn && f.imapOn && f.copyNote && h("p", { class: `note tight test ${f.copyNote.ok ? "ok" : "bad"}` }, f.copyNote.text)),
    h("section", { class: "section" },
      h("div", { class: "btn-row padded-x" },
        h("button", { class: "btn ghost small", disabled: state.busy, onClick: testMailbox }, state.busy && !th ? t("Testing…") : t("Test connection")),
        th && ["imap", "smtp"].filter((p) => th[p]).map((p) => h("span", { class: `test ${th[p].ok ? "ok" : "bad"}` },
          `${p.toUpperCase()}: ${th[p].ok ? (p === "imap" ? tn(th[p].folders.length, "ok, {n} folder", "ok, {n} folders") : "ok") : th[p].error}`)))),
    !f.isNew && h("section", { class: "section" },
      h("h2", {}, t("Who uses it")),
      h("p", { class: "note tight" }, f.existing.agents.length ? t("Agents: {agents}.", { agents: f.existing.agents.join(", ") }) : t("No agent has access to this mailbox.")),
      h("div", { class: "plain" }, h("div", { class: "item" },
        h("button", { class: `btn quiet small bare${f.confirmDelete ? " danger" : ""}`, disabled: state.busy, onClick: deleteMailbox },
          f.confirmDelete ? t("Remove from mailgrant? Tap again") : t("Remove mailbox from mailgrant"))))),
  ], h("button", { class: "btn small", disabled: state.busy, onClick: saveMailbox }, f.isNew ? t("Add") : t("Save")));
}

function agentPane() {
  const f = state.form;
  const r = state.reveal;
  if (!f) return formPane(t("Agent"), r ? revealBox(r) : h("div", { class: "empty" }, t("Opening…")));
  const boxes = state.me.mailboxes;
  return formPane(f.isNew ? t("New agent") : f.existing.name, [
    r && h("section", { class: "section first" }, revealBox(r)),
    h("div", { class: "plain" },
      f.isNew && formField("ag-name", t("Name"), f.name, (e) => { f.name = e.target.value; }, { placeholder: "hermes" }),
      formField("ag-desc", t("Description"), f.description, (e) => { f.description = e.target.value; },
        { placeholder: t("What it is for"), autocapitalize: null, spellcheck: null })),
    h("section", { class: "section" },
      h("h2", {}, t("Can")),
      h("div", { class: "plain" }, scopeInfo().map(([s, label, detail]) =>
        toggleRow(label, f.scopes.has(s), () => { f.scopes.has(s) ? f.scopes.delete(s) : f.scopes.add(s); render(); }, detail)))),
    h("section", { class: "section" },
      h("h2", {}, t("In the mailboxes")),
      h("div", { class: "plain" },
        toggleRow(t("All mailboxes"), f.all, () => { f.all = !f.all; render(); }, t("Includes the ones you add later.")),
        !f.all && boxes.map((m) => toggleRow(m.address, f.boxes.has(m.name), () => {
          f.boxes.has(m.name) ? f.boxes.delete(m.name) : f.boxes.add(m.name); render(); })))),
    f.scopes.has("send") && h("section", { class: "section" },
      h("h2", {}, t("Sending")),
      h("div", { class: "plain" }, toggleRow(t("Send with your approval"), f.approval, () => { f.approval = !f.approval; render(); },
        f.approval ? t("Its mail waits until you approve it here; it gets an id to check on.") :
          t("Off: its mail goes out at once. A client that expects the email to leave right away breaks if you turn this on.")))),
    !f.isNew && h("section", { class: "section" },
      h("h2", {}, t("Token")),
      h("p", { class: "note tight" }, f.existing.token_created_at ? t("Created {date}.", { date: new Date(f.existing.token_created_at).toLocaleString(lang, { dateStyle: "short", timeStyle: "short" }) }) : t("Came from the config.")),
      h("div", { class: "plain" },
        h("div", { class: "item" }, h("button", { class: `btn quiet small bare${f.confirmRotate ? " danger" : ""}`, disabled: state.busy, onClick: rotateToken },
          f.confirmRotate ? t("The current token will stop working. Tap again") : t("Create a new token"))),
        h("div", { class: "item" }, h("button", { class: `btn quiet small bare${f.confirmDelete ? " danger" : ""}`, disabled: state.busy, onClick: deleteAgent },
          f.confirmDelete ? t("Take away all of {agent}'s access? Tap again", { agent: f.existing.name }) : t("Remove agent"))))),
  ], h("button", { class: "btn small", disabled: state.busy, onClick: saveAgent }, f.isNew ? t("Create") : t("Save")));
}

function mailboxesSection() {
  const a = state.admin;
  if (!a) return h("div", { class: "empty" }, t("Loading…"));
  return h("div", { class: "plain" },
    a.mailboxes.map((m) => h("a", { class: "item link-item", href: `#/settings/mailbox/${enc(m.name)}` },
      h("span", { class: "grow" }, h("span", {}, m.address),
        h("span", { class: "mono" }, [m.imap && t("receives"), m.smtp && t("sends")].filter(Boolean).join(" · "))),
      h("span", { class: "mono" }, m.name))),
    h("div", { class: "item" }, h("a", { class: "btn quiet small link-btn", href: "#/settings/mailbox/new" }, t("Add mailbox"))));
}

function manageAgents() {
  const a = state.admin;
  if (!a) return h("div", { class: "empty" }, t("Loading…"));
  const scopeText = (s) => scopeInfo().filter(([k]) => s.includes(k)).map(([, l]) => l.toLocaleLowerCase(lang)).join(", ");
  return [
    h("div", { class: "plain" },
      a.agents.map((x) => h("a", { class: "item link-item", href: `#/settings/agent/${enc(x.name)}` },
        h("span", { class: "grow" }, h("span", { class: "medium" }, x.name),
          h("span", { class: "detail" }, `${scopeText(x.scopes)}${x.description ? ` · ${x.description}` : ""}`)),
        h("span", { class: "mono" }, x.mailboxes === "*" ? t("all") : tn(x.mailboxes.length, "{n} mailbox", "{n} mailboxes")))),
      h("div", { class: "item" }, h("a", { class: "btn quiet small link-btn", href: "#/settings/agent/new" }, t("Add agent")))),
    h("p", { class: "note tight" }, t("Changes apply at once, without a restart. Saving asks for Face ID again.")),
  ];
}

export { loadAdmin, openForm, exportConfig, mailboxPane, agentPane, mailboxesSection, manageAgents, sensitive, revealBox };
