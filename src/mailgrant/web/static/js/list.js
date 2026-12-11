import { guessDevice, register, signIn } from "./auth.js";
import { LIST_VIEWS, WIDE, api, boxByName, enc, h, icon, state, toast, viewTitle, when } from "./core.js";
import { can, loadList, refreshCounts, rowKey, rowsOf } from "./data.js";
import { t, tn } from "./i18n.js";
import { render } from "./main.js";
import { markText } from "./thread.js";

// ── actions on messages ───────────────────────────────────────────────────

const batch = (action, items, extra = {}) => api("/batch", { method: "POST", body: { action, items, ...extra } });

async function actOnRows(action, rows) {
  if (!rows.length) return;
  // A star goes on the newest message of a conversation; taking it off clears them all.
  const items = action === "flag"
    ? rows.map((r) => ({ mailbox: r.mailbox, uid: r.uid }))
    : rows.flatMap((r) => r.members.map((uid) => ({ mailbox: r.mailbox, uid })));
  try {
    const res = await batch(action, items);
    const gone = new Set();
    for (const r of rows) {
      if (action === "seen" || action === "unseen") r.unread = action === "unseen";
      else if (action === "flag" || action === "unflag") {
        r.flagged = action === "flag";
        if (!r.flagged && state.view === "starred") gone.add(r);
      } else gone.add(r);
    }
    if (gone.size) state.list = state.list.filter((r) => !gone.has(r));
    if (action === "archive") toast(tn(rows.length, "Archived.", "{n} archived."));
    if (action === "trash") toast(tn(rows.length, "Moved to the trash.", "{n} moved to the trash."));
    if (res.errors?.length) toast(res.errors.map((e) => `${e.mailbox}: ${e.error}`).join(" · "));
    refreshCounts();
  } catch (e) {
    toast(e.message);
  }
  render();
}

function startSelecting(key) {
  state.selecting = true;
  state.selected = new Set(key ? [key] : []);
  render();
}

function stopSelecting(redraw = true) {
  state.selecting = false;
  state.selected = new Set();
  if (redraw) render();
}

// Lifting the finger after a long press produces a tap on whatever row is
// under it once the list is redrawn; that tap must not toggle anything.
let gesture = { pressed: false, at: 0 };

// Called by boot() on every pointerup/pointercancel, wherever the finger lands.
function releaseGesture() {
  if (gesture.pressed) gesture = { pressed: false, at: Date.now() };
}

function toggleSelect(key) {
  if (gesture.pressed || Date.now() - gesture.at < 400) return;
  state.selected.has(key) ? state.selected.delete(key) : state.selected.add(key);
  render();
}

const selectedRows = () => state.list.filter((m) => state.selected.has(rowKey(m)));

// ── views ─────────────────────────────────────────────────────────────────

function authView() {
  const inviting = !!state.invite;
  // First device without an invite link: the setup code from the server's env.
  const bySetup = !inviting && !state.hasPasskeys && state.setupCode;
  let nameInput, codeInput;
  if (bySetup) {
    const submit = () => register(nameInput.value.trim() || guessDevice(), codeInput.value.trim());
    return h("main", { class: "auth" },
      h("div", {},
        h("div", { class: "brand" }, "mailgrant", h("i", {}, ".")),
        h("p", {}, t("First sign-in. Enter the setup code and create this device's passkey.")),
      ),
      h("form", { class: "actions", onSubmit: (e) => { e.preventDefault(); submit(); } },
        (codeInput = h("input", { "aria-label": t("Setup code"), placeholder: t("Setup code"),
          autocomplete: "one-time-code", autocapitalize: "off", spellcheck: "false", required: true })),
        (nameInput = h("input", { "aria-label": t("This device's name"), value: guessDevice(), maxlength: 60 })),
        h("button", { class: "btn", type: "submit", disabled: state.busy }, icon("face"), t("Create passkey")),
        h("p", { class: "foot" }, t("The code is the server's MAILGRANT_SETUP_CODE. It stops working once the first passkey exists.")),
      ),
    );
  }
  return h("main", { class: "auth" },
    h("div", {},
      h("div", { class: "brand" }, "mailgrant", h("i", {}, ".")),
      h("p", {}, inviting ? t("Create this device's passkey. It uses Face ID, your fingerprint or the device passcode.") : t("All your mailboxes in one place, and what the agents did in them.")),
    ),
    h("div", { class: "actions" },
      inviting && (nameInput = h("input", { "aria-label": t("This device's name"), value: guessDevice(), maxlength: 60 })),
      h("button", { class: "btn", disabled: state.busy, onClick: () => (inviting ? register(nameInput.value.trim() || guessDevice()) : signIn()) },
        icon("face"), inviting ? t("Create passkey") : t("Sign in with passkey")),
      h("p", { class: "foot" }, inviting ? t("The invite works only once.") :
        state.hasPasskeys ? t("First time on this device? Create an invite in Settings on a device that is already signed in.") :
        t("No passkey yet. On the server, run mailgrant invite and open the link here.")),
    ),
  );
}

function sidebar(r, drawer = false) {
  const boxes = state.me.mailboxes.filter((m) => m.imap);
  const inList = LIST_VIEWS.includes(r.name) || r.name === "m";
  const at = (view, box = "all") => inList && state.view === view && (view !== "inbox" || state.box === box) ? "page" : null;
  return h("aside", { class: drawer ? "side drawer" : "side", "aria-label": t("Menu") },
    h("div", { class: "wordmark" }, h("span", {}, "mailgrant", h("i", {}, ".")),
      drawer && h("button", { type: "button", class: "icon-btn plain drawer-close", "aria-label": t("Close menu"), onClick: () => { state.drawer = false; render(); } }, icon("close"))),
    can("send") && h("a", { href: "#/compose", class: "btn small side-compose" }, t("Compose")),
    h("nav", { "aria-label": t("Folders") },
      h("a", { href: "#/inbox", "aria-current": at("inbox") },
        h("span", {}, t("All mailboxes")), state.total ? h("span", { class: "count" }, state.total) : null),
      h("a", { href: "#/starred", "aria-current": at("starred") }, h("span", {}, t("Starred"))),
      h("a", { href: "#/sent", "aria-current": at("sent") }, h("span", {}, t("Sent"))),
      can("send") && h("a", { href: "#/drafts", "aria-current": at("drafts") }, h("span", {}, t("Drafts")))),
    h("nav", { "aria-label": t("Mailboxes") },
      h("span", { class: "side-label" }, t("Mailboxes")),
      boxes.map((m) => h("a", { href: `#/inbox/${enc(m.name)}`, "aria-current": at("inbox", m.name) },
        h("span", {}, m.address), state.counts[m.name] ? h("span", { class: "count" }, state.counts[m.name]) : null)),
    ),
    h("nav", { class: "bottom", "aria-label": t("More") },
      h("a", { href: "#/agents", "aria-current": r.name === "agents" ? "page" : null }, h("span", {}, t("Agents"))),
      h("a", { href: "#/log", "aria-current": r.name === "log" ? "page" : null }, h("span", {}, t("Log"))),
      (state.pendingApprovals > 0 || r.name === "approvals") && h("a", { href: "#/approvals", "aria-current": r.name === "approvals" ? "page" : null },
        h("span", {}, t("Approvals")), state.pendingApprovals ? h("span", { class: "count accent" }, state.pendingApprovals) : null),
      h("a", { href: "#/settings", "aria-current": r.name === "settings" ? "page" : null }, h("span", {}, t("Settings"))),
    ),
  );
}

// Swipe right: read/unread. Swipe left: archive. Long press: select.
function attachGestures(wrap, row, m) {
  let x0 = 0, y0 = 0, dx = 0, pid = null, active = false, swiping = false, press = null;
  const settle = () => {
    row.classList.remove("dragging");
    row.style.transform = "";
    wrap.classList.remove("swipe-left", "swipe-right", "armed");
  };
  row.addEventListener("click", (e) => {
    if (Date.now() - (row._gestureAt || 0) < 600) { e.preventDefault(); e.stopPropagation(); }
  }, true);
  wrap.addEventListener("pointerdown", (e) => {
    if (e.pointerType === "mouse" || e.target.closest(".star")) return;
    x0 = e.clientX; y0 = e.clientY; dx = 0; pid = e.pointerId; active = true; swiping = false;
    press = setTimeout(() => {
      if (!active || swiping) return;
      active = false;
      row._gestureAt = Date.now();
      gesture = { pressed: true, at: row._gestureAt };
      navigator.vibrate?.(10);
      startSelecting(rowKey(m));
    }, 550);
  });
  wrap.addEventListener("pointermove", (e) => {
    if (!active || e.pointerId !== pid) return;
    const mx = e.clientX - x0;
    const my = e.clientY - y0;
    if (!swiping) {
      if (Math.abs(my) > 10) { active = false; clearTimeout(press); return; }
      if (Math.abs(mx) < 12) return;
      swiping = true;
      clearTimeout(press);
      row.classList.add("dragging");
      try { wrap.setPointerCapture(pid); } catch (_) { /* pointer already gone */ }
    }
    dx = Math.max(-150, Math.min(150, mx));
    row.style.transform = `translateX(${dx}px)`;
    wrap.classList.toggle("swipe-right", dx > 0);
    wrap.classList.toggle("swipe-left", dx < 0);
    wrap.classList.toggle("armed", Math.abs(dx) > 80);
  });
  const end = () => {
    clearTimeout(press);
    if (gesture.pressed) gesture = { pressed: false, at: Date.now() };
    if (!active) return;
    active = false;
    if (!swiping) return;
    row._gestureAt = Date.now();
    row.classList.remove("dragging");
    if (dx > 80) { settle(); actOnRows(m.unread ? "seen" : "unseen", [m]); }
    else if (dx < -80) { row.style.transform = "translateX(-100%)"; setTimeout(() => actOnRows("archive", [m]), 180); }
    else settle();
  };
  wrap.addEventListener("pointerup", end);
  wrap.addEventListener("pointercancel", () => {
    clearTimeout(press);
    if (gesture.pressed) gesture = { pressed: false, at: Date.now() };
    if (active && swiping) settle();
    active = false;
  });
}

function rowView(m) {
  const key = rowKey(m);
  const selected = state.selected.has(key);
  const cls = `row${m.unread ? " unread" : ""}${selected ? " selected" : ""}`;
  const kids = [
    state.selecting ? h("span", { class: `check${selected ? " on" : ""}`, "aria-hidden": "true" }, selected && icon("check"))
      : m.unread && h("span", { class: "dot", "aria-label": t("Unread") }),
    h("div", { class: "top" },
      h("span", { class: "from" }, m.from || m.from_address),
      m.count > 1 && h("span", { class: "thread-n mono" }, m.count),
      h("span", { class: "mono" }, when(m.ts))),
    h("span", { class: "subject" }, m.subject || t("(no subject)")),
    h("span", { class: "mono" }, m.mark ? `${m.mailbox_address} · ${markText(m.mark)}` : m.mailbox_address),
  ];
  const row = state.selecting
    ? h("button", { type: "button", class: cls, "aria-pressed": selected ? "true" : "false", onClick: () => toggleSelect(key) }, kids)
    : h("a", { class: cls, href: `#/m/${enc(m.mailbox)}/${enc(m.uid)}`, "aria-current": state.thread && rowsOf(state.thread).includes(m) ? "true" : null }, kids);
  const star = !state.selecting && (can("mark") || m.flagged) && h("button", {
    type: "button", class: `star${m.flagged ? " on" : ""}`, disabled: !can("mark"),
    "aria-label": m.flagged ? t("Remove star") : t("Add star"), "aria-pressed": m.flagged ? "true" : "false",
    onClick: (e) => { e.preventDefault(); actOnRows(m.flagged ? "unflag" : "flag", [m]); },
  }, icon("star"));
  const wrap = h("div", { class: "row-wrap" },
    h("div", { class: "swipe-bg read", "aria-hidden": "true" }, icon(m.unread ? "mailOpen" : "mail"), m.unread ? t("Read") : t("Unread")),
    h("div", { class: "swipe-bg arch", "aria-hidden": "true" }, t("Archive"), icon("archive")),
    row, star);
  if (!state.selecting && can("mark") && !WIDE.matches) attachGestures(wrap, row, m);
  return wrap;
}

function sentRow(m) {
  const rcpts = m.to || [];
  const to = rcpts.length ? t("To {who}", { who: `${rcpts[0]}${rcpts.length > 1 ? ` +${rcpts.length - 1}` : ""}` }) : t("(no recipient)");
  const by = m.sent_by ? t("{agent} sent", { agent: m.sent_by }) : m.by_you ? t("you") : null;
  return h("a", { class: "row", href: `#/m/${enc(m.mailbox)}/${enc(m.uid)}/${enc(m.folder)}`,
    "aria-current": state.threadKey === `${m.mailbox}/${m.folder}/${m.uid}` ? "true" : null },
    h("div", { class: "top" }, h("span", { class: "from" }, to), h("span", { class: "mono" }, when(m.ts))),
    h("span", { class: "subject" }, m.subject || t("(no subject)")),
    h("span", { class: "mono" }, by ? [m.mailbox_address, " · ", h("span", { class: m.sent_by ? "by-agent" : null }, by)] : m.mailbox_address));
}

function menuButton() {
  return h("button", { type: "button", class: "icon-btn plain menu-btn", "aria-label": t("Open menu"),
    onClick: () => { state.drawer = true; render(); } }, icon("menu"));
}

function draftRow(d) {
  return h("a", { class: "row", href: `#/draft/${enc(d.mailbox)}/${enc(d.uid)}`,
    "aria-current": state.draft?.key === `draft:${d.mailbox}/${d.uid}` ? "true" : null },
    h("div", { class: "top" }, h("span", { class: "from" }, d.to ? t("To {who}", { who: d.to }) : t("(no recipient)")), h("span", { class: "mono" }, when(d.ts))),
    h("span", { class: "subject" }, d.subject || t("(no subject)")),
    h("span", { class: "mono" }, d.mailbox_address));
}

function selectionBar() {
  const rows = selectedRows();
  const allRead = rows.length > 0 && rows.every((r) => !r.unread);
  const allStarred = rows.length > 0 && rows.every((r) => r.flagged);
  const tool = (name, label, action) => h("button", { type: "button", class: "tool", disabled: !rows.length,
    onClick: async () => { await actOnRows(action, rows); stopSelecting(); } }, icon(name), h("span", {}, label));
  return h("div", { class: "selbar", role: "toolbar", "aria-label": t("Actions on the selected messages") },
    tool(allRead ? "mail" : "mailOpen", allRead ? t("Unread") : t("Read"), allRead ? "unseen" : "seen"),
    tool("star", allStarred ? t("Unstar") : t("Star"), allStarred ? "unflag" : "flag"),
    tool("archive", t("Archive"), "archive"),
    can("delete") && tool("trash", t("Trash"), "trash"));
}

function listPane() {
  const boxes = state.me.mailboxes.filter((m) => m.imap);
  const current = state.view === "inbox" ? boxByName(state.box) : null;
  const drafts = state.view === "drafts";
  let search;
  const doSearch = () => { state.q = search.value.trim(); state.limit = 40; loadList(true); };
  const unreadHere = state.box === "all" ? state.total : state.counts[state.box] || 0;
  const sent = state.view === "sent";
  const title = state.view === "inbox" ? (current ? current.address : WIDE.matches ? t("All mailboxes") : t("Inbox")) : viewTitle(state.view);
  const sub = sent ? t("By you and the agents, in every mailbox") :
    state.view === "starred" ? tn(state.list.length, "{n} message", "{n} messages") :
    drafts ? tn((state.drafts || []).length, "{n} draft", "{n} drafts") :
    `${tn(unreadHere, "{n} unread", "{n} unread")} · ${tn(boxes.length, "{n} mailbox", "{n} mailboxes")}`;
  const n = state.selected.size;
  const chip = (label, href, pressed, count) => h("a", { class: "chip", href, "aria-pressed": pressed ? "true" : "false" },
    label, count ? h("span", { class: "n" }, count) : null);
  const head = state.selecting
    ? h("div", { class: "hdr-row sel-row" },
        h("button", { type: "button", class: "btn quiet small bare", onClick: () => stopSelecting() }, t("Cancel")),
        h("strong", { class: "bar-title" }, n ? tn(n, "{n} selected", "{n} selected") : t("Select messages")),
        h("button", { type: "button", class: "btn quiet small bare", onClick: () => {
          state.selected = n === state.list.length ? new Set() : new Set(state.list.map(rowKey)); render(); } },
          n === state.list.length && n ? t("None") : t("All")))
    : h("div", { class: "hdr-row" },
        h("div", { class: "hdr-title" }, menuButton(), h("div", {}, h("h1", { class: "title" }, title), h("div", { class: "sub" }, sub))),
        h("div", { class: "hdr-actions" },
          !drafts && !sent && can("mark") && state.list.length > 0 && h("button", { type: "button", class: "btn quiet small", onClick: () => startSelecting() }, t("Select")),
          can("send") && h("a", { href: "#/compose", class: "icon-btn", "aria-label": t("Write an email") }, icon("pencil"))));
  return h("section", { class: "pane pane-list", "aria-label": t("Messages") },
    h("header", { class: "hdr" },
      head,
      !drafts && !state.selecting && h("label", { class: "search" }, icon("search"),
        search = h("input", { id: "q", type: "search", placeholder: t("Search"), "aria-label": t("Search the mailboxes"), value: state.q,
          onKeydown: (e) => e.key === "Enter" && doSearch(), onSearch: doSearch })),
      !state.selecting && h("div", { class: "chips", role: "group", "aria-label": t("Filter") },
        chip(t("All"), "#/inbox", state.view === "inbox" && state.box === "all", state.total),
        chip(t("Starred"), "#/starred", state.view === "starred"),
        chip(t("Sent"), "#/sent", sent),
        can("send") && chip(t("Drafts"), "#/drafts", drafts),
        boxes.map((m) => chip(m.address, `#/inbox/${enc(m.name)}`, state.view === "inbox" && state.box === m.name, state.counts[m.name])))),
    h("div", { class: "scroll", "data-key": `list:${state.view}|${state.box}|${state.q}` },
      state.listErrors.map((e) => h("div", { class: "err" }, `${e.mailbox}: ${e.error}`)),
      drafts ? (
        state.drafts === null ? h("div", { class: "empty" }, t("Loading…")) :
        !state.drafts.length ? h("div", { class: "empty" }, t("No drafts. Whatever you start writing is kept here.")) :
        h("div", { class: "rows" }, state.drafts.map(draftRow))
      ) : (
        state.loadingList && !state.list.length ? h("div", { class: "empty" }, t("Loading…")) :
        !state.list.length ? h("div", { class: "empty" }, state.q ? t("Nothing found.") : state.view === "starred" ? t("No starred messages.") :
          sent ? t("Nothing sent yet. What you and the agents send shows up here.") : t("No messages here.")) :
        h("div", { class: "rows" }, state.list.map(sent ? sentRow : rowView))
      ),
      !drafts && state.fetched >= state.limit && h("button", { class: "more", onClick: () => { state.limit += 40; loadList(true); } },
        state.loadingList ? t("Loading…") : t("Load older messages")),
    ),
    state.selecting && selectionBar(),
  );
}

export { releaseGesture, batch, stopSelecting, authView, sidebar, menuButton, listPane };
