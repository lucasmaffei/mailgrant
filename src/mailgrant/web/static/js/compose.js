import { api, boxByName, clock, enc, go, h, icon, state, toast } from "./core.js";
import { lang, t } from "./i18n.js";
import { render } from "./main.js";
import { size } from "./thread.js";

// ── writing: drafts, replies, forwards ────────────────────────────────────

const MAX_ATTACH = 25 * 1024 * 1024;
let saveTimer = null;

const emailOf = (s) => ((/<([^>]+)>/.exec(s || "") || [])[1] || s || "").trim().toLowerCase();

// "Ana <a@x>, "Silva, B" <b@y>" → two entries: commas inside quotes or <> don't split.
function splitAddrs(text) {
  const out = [];
  let cur = "";
  let quoted = false;
  let angle = false;
  for (const ch of text || "") {
    if (ch === '"') quoted = !quoted;
    else if (ch === "<") angle = true;
    else if (ch === ">") angle = false;
    if ((ch === "," || ch === ";") && !quoted && !angle) {
      if (cur.trim()) out.push(cur.trim());
      cur = "";
    } else cur += ch;
  }
  if (cur.trim()) out.push(cur.trim());
  return out.filter((a) => a.includes("@"));
}

function myAddresses() {
  const mine = new Set();
  for (const m of state.me.mailboxes) {
    mine.add(emailOf(m.address));
    m.from_options.forEach((f) => mine.add(emailOf(f)));
  }
  return mine;
}

function signature(box) {
  const s = (state.prefs?.signatures?.[box] || "").trim();
  return s ? `\n\n-- \n${s}` : "";
}

const longDate = (m) => new Date(m.ts * 1000).toLocaleString(lang, { dateStyle: "short", timeStyle: "short" });

function quoted(m) {
  const lines = (m.body || "").replace(/\s+$/, "").split("\n").map((l) => (l ? `> ${l}` : ">")).join("\n");
  return `\n\n${t("On {date}, {sender} wrote:", { date: longDate(m), sender: m.from_raw || m.from })}\n${lines}`;
}

function forwarded(m) {
  return `\n\n${t("---------- Forwarded message ----------")}\n` +
    `${t("From:")} ${m.from_raw || m.from}\n${t("Date:")} ${longDate(m)}\n${t("Subject:")} ${m.subject}\n${t("To:")} ${m.to || ""}` +
    (m.cc ? `\nCc: ${m.cc}` : "") + `\n\n${m.body || ""}`;
}

// What the person wrote, ignoring From: opening the editor and closing it again
// (or only switching the sender) must not leave a draft behind.
const snapshot = (d) => JSON.stringify([d.to, d.cc, d.bcc, d.subject, d.body, d.attachments.length]);
const worthSaving = (d) => !!d.saved || snapshot(d) !== d.initial;

function blankDraft(key, mode, mailbox) {
  return { key, mode, mailbox, from: "", to: "", cc: "", bcc: "", showCc: false, subject: "", body: "",
    in_reply_to: null, references: null, attachments: [], saved: null, dirty: false, status: "", sig: "" };
}

function startDraft(mode, m, key) {
  const sendable = state.me.mailboxes.filter((x) => x.smtp);
  if (mode === "new") {
    const first = sendable.find((x) => x.name === state.box) || sendable[0];
    const d = blankDraft(key, mode, first?.name || "");
    d.sig = signature(d.mailbox);
    d.body = d.sig;
    d.initial = snapshot(d);
    state.draft = d;
    return;
  }
  const th = state.thread;
  const d = blankDraft(key, mode, th.mailbox);
  d.sig = signature(th.mailbox);
  const subject = m.subject || "";
  if (mode === "forward") {
    d.subject = /^(fwd?|enc|tr|rv|转发)\s*[:：]/i.test(subject) ? subject : `Fwd: ${subject}`;
    d.body = d.sig + forwarded(m);
    d.attachments = m.attachments.map((a) => ({ kind: "ref", ref: { mailbox: th.mailbox, folder: m.folder, uid: m.uid, index: a.index },
      filename: a.filename || t("attachment"), size: a.size }));
  } else {
    const mine = myAddresses();
    // Answering my own sent message means writing to its recipients again.
    const to = m.sent ? splitAddrs(m.to) : splitAddrs(m.reply_to || m.from_raw || m.from_address);
    d.to = to.join(", ");
    if (mode === "replyall") {
      const taken = new Set(to.map(emailOf));
      const others = [...(m.sent ? [] : splitAddrs(m.to)), ...splitAddrs(m.cc)].filter((a) => {
        const e = emailOf(a);
        if (mine.has(e) || taken.has(e)) return false;
        taken.add(e);
        return true;
      });
      d.cc = others.join(", ");
      d.showCc = !!d.cc;
    }
    d.subject = /^(re|aw|回复)\s*[:：]/i.test(subject) ? subject : `Re: ${subject}`;
    d.body = d.sig + quoted(m);
    d.in_reply_to = m.message_id;
    d.references = `${m.references || ""} ${m.message_id || ""}`.trim();
  }
  d.initial = snapshot(d);
  state.draft = d;
}

async function openDraft(box, uid) {
  const key = `draft:${box}/${uid}`;
  if (state.draft?.key === key) return render();
  await leaveDraft();
  state.draft = null;
  render();
  const x = await api(`/drafts/${enc(box)}/${enc(uid)}`);
  const options = state.me.mailboxes.find((m) => m.name === box)?.from_options || [];
  const at = options.findIndex((f) => emailOf(f) === emailOf(x.from));
  const d = blankDraft(key, "draft", box);
  Object.assign(d, {
    from: at > 0 ? options[at] : "", to: x.to, cc: x.cc, bcc: x.bcc, showCc: !!(x.cc || x.bcc),
    subject: x.subject, body: x.body, in_reply_to: x.in_reply_to, references: x.references,
    attachments: x.attachments.map((a) => ({ kind: "ref", ref: { mailbox: box, folder: x.folder, uid: x.uid, index: a.index },
      filename: a.filename || t("attachment"), size: a.size })),
    saved: { mailbox: box, uid: x.uid }, sig: signature(box),
  });
  d.initial = snapshot(d);
  state.draft = d;
  render();
}

function draftPayload(d) {
  return {
    mailbox: d.mailbox, from_address: d.from || null,
    to: splitAddrs(d.to), cc: splitAddrs(d.cc), bcc: splitAddrs(d.bcc),
    subject: d.subject, body_text: d.body, in_reply_to: d.in_reply_to, references: d.references,
    attachments: d.attachments.map((a) => (a.kind === "upload"
      ? { filename: a.filename, content_type: a.content_type, data: a.data } : { ref: a.ref })),
  };
}

function setDraftStatus(d, text) {
  d.status = text;
  const el = document.getElementById("draft-status");
  if (el && state.draft === d) el.textContent = text;
}

function touchDraft() {
  const d = state.draft;
  if (!d) return;
  d.dirty = true;
  d.confirmDiscard = false;
  clearTimeout(saveTimer);
  if (!d.noDrafts && worthSaving(d)) saveTimer = setTimeout(() => saveDraft(d), 2500);
}

// Saves a new version in the mailbox's Drafts folder and erases the previous
// one. Attachments then point at the saved draft, so they upload only once.
function saveDraft(d = state.draft) {
  if (!d || d.noDrafts) return Promise.resolve();
  clearTimeout(saveTimer);
  if (d.saving) {
    d.again = true;
    return d.saving;
  }
  if (!d.dirty || !worthSaving(d)) return Promise.resolve();
  d.dirty = false;
  const sent = d.attachments.slice();
  setDraftStatus(d, t("Saving…"));
  d.saving = (async () => {
    try {
      const r = await api("/drafts", { method: "PUT", body: { ...draftPayload(d), replace: d.saved } });
      d.saved = r.uid ? { mailbox: r.mailbox, uid: r.uid } : null;
      if (r.uid) {
        sent.forEach((a, i) => {
          const at = d.attachments.indexOf(a);
          if (at >= 0 && r.attachments[i]) {
            d.attachments[at] = { kind: "ref", ref: { mailbox: r.mailbox, folder: r.folder, uid: r.uid, index: r.attachments[i].index },
              filename: a.filename, size: a.size };
          }
        });
      }
      setDraftStatus(d, t("Draft saved {time}", { time: clock(new Date()) }));
      state.drafts = null;
    } catch (e) {
      d.dirty = true;
      if (e.status === 409) {
        d.noDrafts = true;
        setDraftStatus(d, t("This mailbox has no Drafts folder"));
      } else setDraftStatus(d, t("Draft not saved"));
    } finally {
      d.saving = null;
      if (d.again) {
        d.again = false;
        await saveDraft(d);
      }
    }
  })();
  return d.saving;
}

async function leaveDraft() {
  const d = state.draft;
  if (!d) return;
  clearTimeout(saveTimer);
  state.draft = null;
  if (d.dirty && !d.noDrafts && worthSaving(d)) {
    await saveDraft(d);
    if (d.saved) toast(t("Draft saved."));
  } else if (d.saving) await d.saving;
}

function closeCompose() {
  history.length > 1 ? history.back() : go("/inbox");
}

async function discardDraft() {
  const d = state.draft;
  if (!d.confirmDiscard) {
    d.confirmDiscard = true;
    render();
    return;
  }
  clearTimeout(saveTimer);
  state.draft = null;
  if (d.saving) await d.saving;
  if (d.saved?.uid) await api(`/drafts/${enc(d.saved.mailbox)}/${enc(d.saved.uid)}`, { method: "DELETE" }).catch((e) => toast(e.message));
  state.drafts = null;
  toast(t("Draft discarded."));
  d.mode === "draft" ? go("/drafts") : closeCompose();
}

async function addFiles(files) {
  const d = state.draft;
  const used = () => d.attachments.reduce((n, a) => n + (a.size || 0), 0);
  for (const f of files) {
    if (used() + f.size > MAX_ATTACH) {
      toast(t("Attachments are over 25 MB."));
      break;
    }
    const data = await new Promise((ok, fail) => {
      const r = new FileReader();
      r.onload = () => ok(String(r.result).split(",")[1] || "");
      r.onerror = () => fail(new Error(t("Couldn't read {name}.", { name: f.name })));
      r.readAsDataURL(f);
    });
    d.attachments.push({ kind: "upload", filename: f.name, content_type: f.type || "application/octet-stream", size: f.size, data });
  }
  touchDraft();
  render();
}

async function sendDraft() {
  const d = state.draft;
  if (!splitAddrs(d.to).length) return toast(t("Add a recipient."));
  clearTimeout(saveTimer);
  state.busy = true;
  render();
  try {
    if (d.saving) await d.saving;
    await api("/send", { method: "POST", body: { ...draftPayload(d), draft: d.saved } });
    toast(t("Sent."));
    state.draft = null;
    state.drafts = null;
    if (["reply", "replyall", "forward"].includes(d.mode)) {
      state.threadKey = null; // reload it to show the answer
      closeCompose();
    } else go(d.mode === "draft" ? "/drafts" : "/inbox");
  } catch (e) {
    toast(e.message);
  } finally {
    state.busy = false;
    render();
  }
}

function changeFrom(value) {
  const d = state.draft;
  const [box, from] = value.split("|");
  const sig = signature(box);
  const untouched = snapshot(d) === d.initial;
  if (d.sig && d.body.includes(d.sig)) d.body = d.body.replace(d.sig, sig);
  else if (!d.sig && sig && d.mode === "new" && !d.body.trim()) d.body = sig;
  d.sig = sig;
  if (untouched) d.initial = snapshot(d);
  d.mailbox = box;
  d.from = from;
  touchDraft();
  render();
}

// ── the editor ─────────────────────────────────────────────────────────────

function composePane() {
  const d = state.draft;
  if (!d) return h("section", { class: "pane pane-detail" }, h("div", { class: "empty" }, t("Opening…")));
  const sendable = state.me.mailboxes.filter((m) => m.smtp);
  const answering = ["reply", "replyall"].includes(d.mode) || (d.mode === "draft" && d.in_reply_to);
  const options = (answering ? sendable.filter((m) => m.name === d.mailbox) : sendable).flatMap((m) =>
    m.from_options.map((f, i) => ({ value: `${m.name}|${i === 0 ? "" : f}`, label: f })));
  const bind = (field) => (e) => { d[field] = e.target.value; touchDraft(); };
  const title = { new: t("New email"), reply: t("title|Reply"), replyall: t("title|Reply all"), forward: t("Forward"), draft: t("Draft") }[d.mode];
  const field = (id, label, value, extra = {}) => h("div", { class: "field" }, h("label", { for: id }, label),
    h("input", { id, value, onInput: bind(id), autocapitalize: id === "subject" ? null : "off", spellcheck: id === "subject" ? null : "false",
      inputmode: id === "subject" ? null : "email", autocomplete: id === "subject" ? "off" : "email", ...extra }));
  const files = h("input", { id: "files", type: "file", multiple: true, class: "sr", tabindex: "-1",
    onChange: (e) => { addFiles([...e.target.files]).catch((err) => toast(err.message)); e.target.value = ""; } });
  return h("section", { class: "pane pane-detail", "aria-label": title },
    h("div", { class: "compose-bar" },
      h("button", { type: "button", class: "btn quiet small", onClick: closeCompose }, t("Close")),
      h("strong", { class: "bar-title" }, title),
      h("div", { class: "bar-tools" },
        worthSaving(d) && h("button", { type: "button", class: d.confirmDiscard ? "btn quiet small danger" : "icon-btn plain",
          "aria-label": t("Discard draft"), title: t("Discard draft"), onClick: discardDraft }, d.confirmDiscard ? t("Discard?") : icon("trash")),
        h("button", { type: "button", class: "btn small", disabled: state.busy, onClick: sendDraft }, state.busy ? t("Sending…") : t("Send")))),
    h("div", { class: "scroll col", "data-key": `c:${d.key}` },
      h("div", { class: "field" }, h("label", { for: "from" }, t("From")),
        h("select", { id: "from", onChange: (e) => changeFrom(e.target.value) },
          options.map((o) => h("option", { value: o.value, selected: o.value === `${d.mailbox}|${d.from}` ? true : null }, o.label)))),
      h("div", { class: "field" }, h("label", { for: "to" }, t("To")),
        h("input", { id: "to", value: d.to, onInput: bind("to"), inputmode: "email", autocomplete: "email", autocapitalize: "off", spellcheck: "false" }),
        !d.showCc && h("button", { type: "button", class: "btn quiet small bare", onClick: () => { d.showCc = true; render(); document.getElementById("cc")?.focus(); } }, t("Cc Bcc"))),
      d.showCc && field("cc", "Cc", d.cc),
      d.showCc && field("bcc", t("Bcc"), d.bcc),
      field("subject", t("Subject"), d.subject),
      d.attachments.length > 0 && h("div", { class: "att-list" }, d.attachments.map((x, i) =>
        h("span", { class: "att" }, icon("file"), h("span", { class: "att-name" }, x.filename), h("span", { class: "mono" }, size(x.size)),
          h("button", { type: "button", class: "att-x", "aria-label": t("Remove {name}", { name: x.filename }),
            onClick: () => { d.attachments.splice(i, 1); touchDraft(); render(); } }, icon("close"))))),
      h("textarea", { id: "body", class: "editor", "aria-label": t("Message"), onInput: bind("body") }, d.body),
      h("div", { class: "compose-foot" },
        files,
        h("label", { for: "files", class: "btn ghost small" }, icon("clip"), t("Attach")),
        h("span", { id: "draft-status", class: "mono" }, d.status)),
      h("p", { class: "note" }, answering ? t("Goes in the same conversation and is kept in the Sent folder of {mailbox}.", { mailbox: boxByName(d.mailbox)?.address || "" }) :
        t("Kept in the Sent folder of the chosen mailbox. The draft saves itself while you write."))),
  );
}

export { startDraft, openDraft, saveDraft, leaveDraft, composePane };
