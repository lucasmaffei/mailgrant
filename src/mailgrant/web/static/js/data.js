import { loadAdmin } from "./admin.js";
import { api, enc, state } from "./core.js";
import { lang, setLanguage, storedLang, t } from "./i18n.js";
import { batch } from "./list.js";
import { render } from "./main.js";

// ── data ──────────────────────────────────────────────────────────────────

async function loadMe() {
  const [me, prefs] = await Promise.all([api("/me"), api("/prefs")]);
  state.me = me;
  state.prefs = prefs;
  // A choice made in Ajustes on another device wins; "" follows this browser.
  if ((prefs.lang || "") !== storedLang()) await setLanguage(prefs.lang || "");
  // Pushes are written before any page is open: tell the server what we speak.
  if (prefs.ui_lang !== lang) api("/prefs", { method: "PUT", body: { ui_lang: lang } }).then((x) => { state.prefs = x; }).catch(() => {});
  refreshCounts();
}

const can = (scope) => !!state.me?.scopes.includes(scope);

async function refreshCounts() {
  try {
    const c = await api("/counts");
    state.counts = c.unseen;
    state.total = c.total;
    if ("setAppBadge" in navigator) c.total ? navigator.setAppBadge(c.total) : navigator.clearAppBadge();
    render();
  } catch (_) {
    /* counts are a nicety */
  }
}

const wantedList = () => `${state.view}|${state.box}|${state.q}|${state.limit}`;

async function loadList(force = false) {
  const key = wantedList();
  if (!force && key === state.listKey && state.list.length) return;
  // Another list empties the screen; "load more" (a bigger limit) keeps it.
  if (key.replace(/\|\d+$/, "") !== (state.listKey || "").replace(/\|\d+$/, "")) {
    state.list = [];
    state.listErrors = [];
  }
  state.loadingList = true;
  render();
  try {
    const params = new URLSearchParams({ limit: state.limit, view: state.view });
    if (state.box !== "all") params.set("mailbox", state.box);
    if (state.q) params.set("q", state.q);
    const data = await api(`/inbox?${params}`);
    // A slower answer for a list the person already left must not replace the current one.
    if (wantedList() !== key) return;
    state.list = data.messages;
    state.fetched = data.fetched;
    state.listErrors = data.errors;
    state.listKey = key;
  } finally {
    if (wantedList() === key) state.loadingList = false;
    render();
  }
}

async function loadDrafts() {
  state.loadingList = true;
  render();
  try {
    const data = await api("/drafts");
    state.drafts = data.drafts;
    state.listErrors = data.errors;
  } finally {
    state.loadingList = false;
    render();
  }
}

function clearThread() {
  state.thread = null;
  state.threadKey = null;
}

const msgKey = (m) => `${m.folder}/${m.uid}`;
const rowKey = (m) => `${m.mailbox}/${m.uid}`;

async function openThread(box, uid, folder, markSeen = true) {
  const key = `${box}/${folder || ""}/${uid}`;
  if (state.threadKey === key && state.thread) return render();
  state.threadKey = key;
  state.thread = null;
  render();
  const th = await api(`/thread/${enc(box)}/${enc(uid)}${folder ? `?folder=${enc(folder)}` : ""}`);
  if (state.threadKey !== key) return;
  state.thread = th;
  const last = th.messages.length - 1;
  state.expanded = new Set(th.messages.filter((m, i) => i === last || m.unread || m.opened).map(msgKey));
  render();
  const unread = th.messages.filter((m) => m.unread && !m.sent).map((m) => m.uid);
  if (markSeen && th.can.mark && unread.length) {
    await batch("seen", unread.map((u) => ({ mailbox: th.mailbox, uid: u })), { folder: th.folder });
    th.messages.forEach((m) => { if (!m.sent) m.unread = false; });
    rowsOf(th).forEach((r) => (r.unread = false));
    refreshCounts();
  }
}

// The message a reply or forward starts from, loading its conversation if needed.
async function threadMessage(box, uid, folder) {
  const find = () => state.thread?.mailbox === box &&
    state.thread.messages.find((m) => String(m.uid) === String(uid) && (!folder || m.folder === folder));
  if (!find()) await openThread(box, uid, folder, false);
  const m = find();
  if (!m) throw new Error(t("Message not found."));
  return m;
}

// List rows that hold any message of this conversation.
const rowsOf = (th) => state.list.filter((r) => r.mailbox === th.mailbox && r.members.some((u) => th.members.includes(u)));

async function loadActivity() {
  const [act, agents] = await Promise.all([api(`/activity?kind=${state.actKind}`), state.agents ? null : api("/agents")]);
  state.activity = act.events;
  if (agents) state.agents = agents;
  render();
}

async function loadSettings() {
  const [prefs, keys, agents] = await Promise.all([api("/prefs"), api("/passkeys"), api("/agents"),
    state.me.manage ? loadAdmin() : null]);
  state.prefs = prefs;
  state.passkeys = keys.passkeys;
  state.agents = agents;
  await checkPush();
  render();
}

async function checkPush() {
  state.push.supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  if (!state.push.supported) return;
  const reg = await navigator.serviceWorker.getRegistration("/app/");
  const sub = reg ? await reg.pushManager.getSubscription() : null;
  state.push.subscribed = !!sub && Notification.permission === "granted";
}

export { loadMe, can, refreshCounts, loadList, loadDrafts, clearThread, msgKey, rowKey, openThread, threadMessage, rowsOf, loadActivity, loadSettings };
