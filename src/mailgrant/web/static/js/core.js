import { lang, t } from "./i18n.js";
import { render } from "./main.js";

const API = "/app/api";
const WIDE = window.matchMedia("(min-width: 1000px)");

const state = {
  authed: false,
  hasPasskeys: false,
  setupCode: false,
  me: null,
  prefs: null,
  counts: {},
  total: 0,
  view: "inbox", // inbox | starred | drafts
  box: "all",
  q: "",
  limit: 40,
  list: [],
  fetched: 0,
  listErrors: [],
  listKey: null,
  loadingList: false,
  drafts: null,
  selecting: false,
  selected: new Set(),
  thread: null,
  threadKey: null,
  expanded: new Set(),
  showImages: new Set(),
  draft: null,
  passkeys: null,
  agents: null,
  activity: null,
  agentPage: null,
  pendingApprovals: 0,
  approvals: null,
  approval: null,
  approvalRefusing: null,
  approvalNote: "",
  actKind: "all",
  invite: null,
  push: { supported: false, subscribed: false },
  busy: false,
  drawer: false,
  admin: null,
  form: null,
  reveal: null,
};

// ── helpers ───────────────────────────────────────────────────────────────

function h(tag, props = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2).toLowerCase(), v);
    else if (k === "value") el.value = v;
    else el.setAttribute(k, v === true ? "" : String(v));
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

const ICONS = {
  inbox: '<path d="M3 13h5l1.5 3h5L16 13h5"/><path d="M5 5h14l2 8v6H3v-6z"/>',
  agents: '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
  settings: '<path d="M4 7h10M18 7h2M4 17h2M10 17h10"/><circle cx="16" cy="7" r="2"/><circle cx="8" cy="17" r="2"/>',
  pencil: '<path d="M4 20h4L19 9l-4-4L4 16z"/><path d="m13.5 6.5 4 4"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
  back: '<path d="m15 5-7 7 7 7"/>',
  mail: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3 7 9 6 9-6"/>',
  trash: '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/>',
  file: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/>',
  face: '<path d="M7 3H5a2 2 0 0 0-2 2v2M17 3h2a2 2 0 0 1 2 2v2M7 21H5a2 2 0 0 1-2-2v-2M17 21h2a2 2 0 0 0 2-2v-2"/><path d="M9 9v1M15 9v1M12 9v4h-1M9.5 16c1.5 1 3.5 1 5 0"/>',
  star: '<path d="m12 3.5 2.6 5.3 5.9.9-4.3 4.1 1 5.8-5.2-2.7-5.2 2.7 1-5.8-4.3-4.1 5.9-.9z"/>',
  archive: '<rect x="3" y="4" width="18" height="5" rx="1"/><path d="M5 9v10h14V9M10 13h4"/>',
  mailOpen: '<path d="M3 10 12 4l9 6v9H3z"/><path d="m3 10 9 6 9-6"/>',
  reply: '<path d="M9 14 4 9l5-5"/><path d="M4 9h10a6 6 0 0 1 6 6v4"/>',
  replyAll: '<path d="M8 14 3 9l5-5"/><path d="M13 14 8 9l5-5"/><path d="M8 9h7a6 6 0 0 1 6 6v4"/>',
  forward: '<path d="m15 14 5-5-5-5"/><path d="M20 9H10a6 6 0 0 0-6 6v4"/>',
  clip: '<path d="m20 11.5-8.2 8.2a5 5 0 0 1-7-7L13 4.5a3.4 3.4 0 0 1 4.8 4.8l-8.2 8.2a1.7 1.7 0 0 1-2.4-2.4l7.5-7.5"/>',
  close: '<path d="M6 6l12 12M18 6 6 18"/>',
  check: '<path d="m5 12 4.5 4.5L19 7"/>',
  menu: '<path d="M4 7h16M4 12h16M4 17h16"/>',
  chevron: '<path d="m9 5 7 7-7 7"/>',
};

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  // A size of its own, so an icon stays small even if the stylesheet is missing.
  svg.setAttribute("width", "20");
  svg.setAttribute("height", "20");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.8");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  svg.innerHTML = ICONS[name]; // static strings only
  return svg;
}

async function api(path, { method = "GET", body, raw = false } = {}) {
  const res = await fetch(API + path, {
    method,
    credentials: "same-origin",
    headers: { "X-Mailgrant": "1", ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (res.status === 401 && !path.startsWith("/auth/")) {
    state.authed = false;
    render();
    throw new Error(t("Session ended. Sign in again."));
  }
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    const err = new Error(data.detail || t("Error {status}", { status: res.status }));
    err.status = res.status;
    throw err;
  }
  if (raw) {
    // A file to save: hand it to the browser as a download.
    const name = (/filename="([^"]+)"/.exec(res.headers.get("content-disposition") || "") || [])[1] || "download";
    const url = URL.createObjectURL(await res.blob());
    const a = h("a", { href: url, download: name });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    return null;
  }
  return res.json();
}

let toastTimer;
function toast(text) {
  document.querySelector(".toast")?.remove();
  const el = h("div", { class: "toast", role: "status" }, text);
  document.body.append(el);
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.remove(), 3200);
}

const b64urlToBytes = (s) => {
  const pad = "=".repeat((4 - (s.length % 4)) % 4);
  const bin = atob((s + pad).replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(bin, (c) => c.charCodeAt(0));
};
const bytesToB64url = (buf) =>
  btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

function when(ts, { withTime = false } = {}) {
  if (!ts) return "";
  const d = new Date(typeof ts === "number" ? ts * 1000 : ts);
  if (Number.isNaN(d.getTime())) return "";
  const today = new Date();
  const days = Math.floor((new Date(today.toDateString()) - new Date(d.toDateString())) / 86400000);
  const hm = clock(d);
  if (days === 0) return hm;
  if (days === 1) return withTime ? `${relDay(-1)} ${hm}` : relDay(-1);
  if (days < 7) return d.toLocaleDateString(lang, { weekday: "short" }).replace(".", "");
  return d.toLocaleDateString(lang, { day: "2-digit", month: "2-digit" });
}

// "8:05 AM" where clocks have 12 hours, "08:05" where they have 24.
const clock = (d) => d.toLocaleTimeString(lang, {
  hour: new Intl.DateTimeFormat(lang, { hour: "numeric" }).resolvedOptions().hour12 ? "numeric" : "2-digit", minute: "2-digit" });
const relDay = (n) => new Intl.RelativeTimeFormat(lang, { numeric: "auto" }).format(n, "day");
const capital = (s) => s.charAt(0).toLocaleUpperCase(lang) + s.slice(1);

function dayLabel(iso) {
  const d = new Date(iso);
  const days = Math.floor((new Date(new Date().toDateString()) - new Date(d.toDateString())) / 86400000);
  if (days === 0 || days === 1) return capital(relDay(-days));
  return d.toLocaleDateString(lang, { day: "numeric", month: "long" });
}

function linkify(text) {
  const out = [];
  const re = /\bhttps?:\/\/[^\s<>()"]+[^\s<>()".,;:!?]/g;
  let last = 0;
  for (const m of text.matchAll(re)) {
    out.push(text.slice(last, m.index));
    out.push(h("a", { href: m[0], target: "_blank", rel: "noopener noreferrer" }, m[0]));
    last = m.index + m[0].length;
  }
  out.push(text.slice(last));
  return out;
}

const standalone = () =>
  window.matchMedia("(display-mode: standalone)").matches || window.navigator.standalone === true;
const isIOS = () => /iPhone|iPad|iPod/.test(navigator.userAgent);
const boxByName = (name) => state.me?.mailboxes.find((m) => m.name === name);
const scopeWord = (s) => ({ read: t("reads"), mark: t("marks"), delete: t("deletes"), send: t("sends") })[s];

// ── routing ───────────────────────────────────────────────────────────────

const LIST_VIEWS = ["inbox", "starred", "sent", "drafts"];
const viewTitle = (v) => ({ inbox: t("Inbox"), starred: t("Starred"), sent: t("Sent"), drafts: t("Drafts") })[v];
const COMPOSE_VIEWS = ["compose", "reply", "replyall", "forward", "draft"];

function route() {
  const parts = (location.hash.replace(/^#\/?/, "") || "inbox").split("/").map(decodeURIComponent);
  return { name: parts[0] || "inbox", args: parts.slice(1) };
}
const go = (path) => (location.hash = path);
const enc = encodeURIComponent;

function listHref() {
  if (state.view === "starred") return "#/starred";
  if (state.view === "sent") return "#/sent";
  if (state.view === "drafts") return "#/drafts";
  return state.box === "all" ? "#/inbox" : `#/inbox/${enc(state.box)}`;
}

export { API, WIDE, state, h, icon, api, toast, b64urlToBytes, bytesToB64url, when, clock, dayLabel, linkify, standalone, isIOS, boxByName, scopeWord, LIST_VIEWS, viewTitle, COMPOSE_VIEWS, route, go, enc, listHref };
