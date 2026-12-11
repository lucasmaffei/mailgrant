import { API, api, enc, go, h, icon, linkify, listHref, state, toast, viewTitle, when } from "./core.js";
import { clearThread, msgKey, refreshCounts, rowsOf } from "./data.js";
import { lang, t, tn } from "./i18n.js";
import { batch } from "./list.js";
import { render } from "./main.js";

// ── a conversation ─────────────────────────────────────────────────────────

function replyHref(kind, th, m) {
  return `#/${kind}/${enc(th.mailbox)}/${enc(m.uid)}/${enc(m.folder)}`;
}

// ── HTML mail ─────────────────────────────────────────────────────────────

// Each render rebuilds the page, and an iframe reloads when it is re-inserted.
// The browser cache answers the reload; remembering the height keeps the
// conversation from jumping while it does.
const frameHeights = new Map();
const senderDomain = (m) => (m.from_address || "").split("@").pop().toLowerCase();

function imagesShown(th, m) {
  const p = state.prefs || {};
  return !m.remote_images || p.images || (p.image_senders || []).includes(senderDomain(m)) || state.showImages.has(`${th.mailbox}/${msgKey(m)}`);
}

function fitFrame(frame, key) {
  const doc = frame.contentDocument;
  const root = doc?.documentElement;
  const body = doc?.body;
  if (!root || !body) return;
  // Mail laid out for 600px is scaled down to the screen instead of scrolling
  // sideways, the way phone mail apps do. A transform, not CSS zoom: browsers
  // disagree on how zoom shows up in measurements, and agree on transforms.
  const measure = () => {
    const height = Math.ceil(body.getBoundingClientRect().height);
    if (height && Math.abs(height - frame.offsetHeight) > 1) {
      frame.style.height = `${height}px`;
      frameHeights.set(key, height);
    }
  };
  const scale = () => {
    ["width", "transform", "box-sizing"].forEach((k) => body.style.removeProperty(k));
    root.style.removeProperty("overflow");
    const wide = root.scrollWidth;
    const room = frame.clientWidth;
    if (wide > room + 2) {
      body.style.setProperty("box-sizing", "border-box", "important");
      body.style.setProperty("width", `${wide}px`, "important");
      body.style.setProperty("transform", `scale(${room / wide})`, "important");
      body.style.setProperty("transform-origin", "0 0", "important");
      root.style.setProperty("overflow", "hidden", "important");
    }
    measure();
  };
  scale();
  new ResizeObserver(measure).observe(body);
  // An image arriving late can widen the layout; that needs a new scale.
  doc.querySelectorAll("img").forEach((img) => img.complete || img.addEventListener("load", scale, { once: true }));
}

function mailFrame(th, m) {
  const images = imagesShown(th, m);
  const key = `${th.mailbox}/${msgKey(m)}${images ? "+img" : ""}`;
  const src = `${API}/messages/${enc(th.mailbox)}/${enc(m.uid)}/html?folder=${enc(m.folder)}${images && m.remote_images ? "&images=1" : ""}`;
  return htmlFrame(src, key, t("Message from {who}", { who: m.from || m.from_address }));
}

// An HTML body in its own sandboxed document, sized to its content.
function htmlFrame(src, key, title) {
  const frame = h("iframe", {
    class: "mail-frame", src, title,
    sandbox: "allow-same-origin allow-popups allow-popups-to-escape-sandbox", referrerpolicy: "no-referrer",
  });
  if (frameHeights.has(key)) frame.style.height = `${frameHeights.get(key)}px`;
  // Not the load event: it waits for every image, and a slow tracking pixel
  // would leave the frame at its default height. The text is enough to start.
  let tries = 0;
  const ready = () => {
    const doc = frame.contentDocument;
    if (doc && doc.URL !== "about:blank" && doc.readyState !== "loading" && doc.body) return fitFrame(frame, key);
    if (++tries < 200 && (frame.isConnected || tries < 5)) setTimeout(ready, 50);
  };
  setTimeout(ready, 0);
  return frame;
}

function imagesBar(th, m) {
  if (imagesShown(th, m)) return null;
  const domain = senderDomain(m);
  const show = () => { state.showImages.add(`${th.mailbox}/${msgKey(m)}`); render(); };
  const always = async () => {
    const list = [...new Set([...(state.prefs.image_senders || []), domain])];
    state.prefs = await api("/prefs", { method: "PUT", body: { image_senders: list } });
    render();
  };
  return h("div", { class: "images-bar" },
    h("span", { class: "grow" }, t("Remote images are blocked. They tell the sender when you open the email.")),
    h("button", { type: "button", class: "btn quiet small bare", onClick: show }, t("Show")),
    domain && h("button", { type: "button", class: "btn quiet small bare", onClick: always }, t("Always from {domain}", { domain })));
}

function threadMessageView(th, m, isLast) {
  const open = state.expanded.has(msgKey(m));
  const many = th.messages.length > 1;
  const who = m.sent ? t("You") : m.from || m.from_address;
  const toggle = () => { open ? state.expanded.delete(msgKey(m)) : state.expanded.add(msgKey(m)); render(); };
  if (!open) {
    return h("button", { type: "button", class: `tmsg folded${m.unread ? " unread" : ""}`, onClick: toggle },
      h("div", { class: "top" }, h("span", { class: "from" }, who), h("span", { class: "mono" }, when(m.ts))),
      h("span", { class: "snippet" }, (m.body || "").replace(/\s+/g, " ").slice(0, 140) || t("(no text)")));
  }
  const path = `/messages/${enc(th.mailbox)}/${enc(m.uid)}`;
  const recipients = [m.to && t("to {who}", { who: m.to }), m.cc && `cc ${m.cc}`].filter(Boolean).join(" · ");
  return h("div", { class: "tmsg" },
    h(many ? "button" : "div", { type: many ? "button" : null, class: "tmsg-head", onClick: many ? toggle : null },
      h("div", { class: "top" }, h("strong", {}, who), h("span", { class: "mono" }, when(m.ts, { withTime: true }))),
      h("span", { class: "mono addr" }, m.sent ? `${m.from_address} · ${t("Sent")}` : m.from_address),
      recipients && h("span", { class: "mono addr" }, recipients)),
    m.html ? [imagesBar(th, m), mailFrame(th, m)] : h("div", { class: "body" }, linkify(m.body || t("(this message has no text)"))),
    m.attachments.map((a) => h("a", { class: "attach", href: `${API}${path}/attachments/${a.index}?folder=${enc(m.folder)}`, download: a.filename || t("attachment") },
      icon("file"), h("span", {}, a.filename || t("attachment")), h("span", { class: "mono" }, size(a.size)))),
    th.can.reply && many && !isLast && h("div", { class: "tmsg-actions" },
      h("a", { class: "btn quiet small bare", href: replyHref("reply", th, m) }, t("Reply")),
      h("a", { class: "btn quiet small bare", href: replyHref("replyall", th, m) }, t("Reply all")),
      h("a", { class: "btn quiet small bare", href: replyHref("forward", th, m) }, t("Forward"))));
}

function threadActions(th) {
  const inbox = th.messages.filter((m) => m.folder === th.folder);
  const newest = inbox[inbox.length - 1];
  const flagged = inbox.some((m) => m.flagged);
  const items = (uids) => uids.map((uid) => ({ mailbox: th.mailbox, uid }));
  const leave = () => { clearThread(); go(listHref().slice(1)); };
  const run = async (fn) => { try { await fn(); } catch (e) { toast(e.message); } render(); };
  return {
    flagged,
    star: () => run(async () => {
      if (!newest) return;
      await batch(flagged ? "unflag" : "flag", items(flagged ? th.members : [newest.uid]), { folder: th.folder });
      inbox.forEach((m) => (m.flagged = !flagged && m === newest));
      rowsOf(th).forEach((r) => (r.flagged = !flagged));
      if (flagged && state.view === "starred") state.list = state.list.filter((r) => !rowsOf(th).includes(r));
    }),
    unread: () => run(async () => {
      if (!newest) return;
      await batch("unseen", items([newest.uid]), { folder: th.folder });
      rowsOf(th).forEach((r) => (r.unread = true));
      refreshCounts();
      leave();
    }),
    move: (action) => run(async () => {
      const res = await batch(action, items(th.members), { folder: th.folder });
      const gone = rowsOf(th);
      state.list = state.list.filter((r) => !gone.includes(r));
      toast(action === "archive" ? t("Conversation archived.") : res.moved_to?.[th.mailbox] ? t("Moved to {folder}.", { folder: res.moved_to[th.mailbox] }) : t("Conversation moved to the trash."));
      refreshCounts();
      leave();
    }),
  };
}

function messagePane() {
  const th = state.thread;
  if (!th) return h("section", { class: "pane pane-detail" }, h("div", { class: "empty" }, state.threadKey ? t("Opening…") : t("Select a message.")));
  const msgs = th.messages;
  const last = msgs[msgs.length - 1];
  const opened = msgs.find((m) => m.opened) || last;
  const a = threadActions(th);
  const hasInbox = th.members.length > 0;
  const iconBtn = (name, label, fn, on) => h("button", { type: "button", class: `icon-btn plain${on ? " on" : ""}`, "aria-label": label, title: label,
    "aria-pressed": on === undefined ? null : on ? "true" : "false", onClick: fn }, icon(name));
  // A function, not an array: the phone bar and the desktop bar each need their own nodes.
  const tools = () => [
    th.can.mark && hasInbox && iconBtn("star", a.flagged ? t("Remove star") : t("Add star"), a.star, a.flagged),
    th.can.archive && hasInbox && iconBtn("archive", t("Archive"), () => a.move("archive")),
    th.can.mark && hasInbox && iconBtn("mail", t("Mark as unread"), a.unread),
    th.can.trash && hasInbox && iconBtn("trash", t("Move to the trash"), () => a.move("trash")),
  ];
  return h("section", { class: "pane pane-detail", "aria-label": t("Conversation") },
    h("div", { class: "detail-bar" },
      h("a", { class: "back", href: listHref() }, icon("back"), viewTitle(state.view) || t("Inbox")),
      h("div", { class: "bar-tools" }, tools())),
    h("div", { class: "detail-tools", hidden: true },
      th.can.reply && h("a", { class: "btn small", href: replyHref("reply", th, last) }, icon("reply"), t("Reply")),
      th.can.reply && h("a", { class: "btn small ghost", href: replyHref("replyall", th, last) }, icon("replyAll"), t("Reply all")),
      th.can.reply && h("a", { class: "btn small ghost", href: replyHref("forward", th, last) }, icon("forward"), t("Forward")),
      h("span", { class: "spacer" }),
      tools()),
    h("div", { class: "scroll", "data-key": `m:${state.threadKey}` },
      h("article", { class: "msg" },
        h("div", { class: "msg-head" },
          h("h1", {}, opened.subject || t("(no subject)")),
          h("span", { class: "mono" }, msgs.length > 1 ? `${tn(msgs.length, "{n} message", "{n} messages")} · ${th.mailbox_address}` : th.mailbox_address),
          th.agents.map((x) => h("span", { class: "agent-line" }, `${markText(x)} ${when(x.ts, { withTime: true })}`))),
        h("div", { class: "thread" }, msgs.map((m, i) => threadMessageView(th, m, i === msgs.length - 1))))),
    th.can.reply && h("div", { class: "detail-foot" },
      h("a", { class: "btn", href: replyHref("reply", th, last) }, t("Reply")),
      h("a", { class: "icon-btn", href: replyHref("replyall", th, last), "aria-label": t("Reply all") }, icon("replyAll")),
      h("a", { class: "icon-btn", href: replyHref("forward", th, last), "aria-label": t("Forward") }, icon("forward"))),
  );
}

function size(bytes) {
  if (!bytes) return "0 KB";
  const mb = (bytes / 1048576).toLocaleString(lang, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
  return bytes >= 1048576 ? `${mb} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

// What an agent did to a message: the API sends a code, the words are ours.
const markText = (x) => (x.what === "replied" ? t("{agent} replied", { agent: x.agent }) : t("{agent} read it", { agent: x.agent }));

export { messagePane, size, markText, htmlFrame };
