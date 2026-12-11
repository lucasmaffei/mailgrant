import { agentPane, mailboxPane, openForm } from "./admin.js";
import { agentPage, agentsPane, loadAgent, loadAgents } from "./agents.js";
import { approvalPage, approvalsPane, loadApproval, loadApprovals } from "./approvals.js";
import { composePane, leaveDraft, openDraft, saveDraft, startDraft } from "./compose.js";
import { COMPOSE_VIEWS, LIST_VIEWS, WIDE, api, go, h, icon, route, state, toast } from "./core.js";
import { clearThread, loadDrafts, loadList, loadMe, loadSettings, openThread, refreshCounts, threadMessage } from "./data.js";
import { setLanguage, storedLang, t, tn } from "./i18n.js";
import { authView, listPane, releaseGesture, sidebar, stopSelecting } from "./list.js";
import { loadLog, logPane } from "./log.js";
import { settingsPane } from "./settings.js";
import { messagePane } from "./thread.js";

async function onRoute() {
  const r = route();
  if (r.name === "invite") {
    state.invite = r.args[0] || null;
    if (!state.authed) return render();
  }
  if (!state.authed) return render();
  state.drawer = false;
  // Leaving the editor keeps what was written: it is saved as a draft.
  if (state.draft && !COMPOSE_VIEWS.includes(r.name)) await leaveDraft();
  if (!LIST_VIEWS.includes(r.name) && r.name !== "m" && state.selecting) stopSelecting(false);
  try {
    if (r.name === "inbox" || r.name === "starred" || r.name === "sent") {
      const box = r.name === "inbox" ? r.args[0] || "all" : "all";
      if (state.view !== r.name || state.box !== box) stopSelecting(false);
      // Rows of another view have another shape (Sent rows list recipients).
      if (state.view !== r.name) { state.list = []; state.listKey = null; }
      state.view = r.name;
      state.box = box;
      clearThread();
      render();
      await loadList();
    } else if (r.name === "drafts") {
      stopSelecting(false);
      state.view = "drafts";
      clearThread();
      render();
      await loadDrafts();
    } else if (r.name === "m") {
      if (!state.list.length && state.view !== "drafts") loadList();
      await openThread(r.args[0], r.args[1], r.args[2]);
    } else if (r.name === "reply" || r.name === "replyall" || r.name === "forward") {
      const key = `${r.name}:${r.args.join("/")}`;
      if (state.draft?.key !== key) {
        await leaveDraft();
        const m = await threadMessage(r.args[0], r.args[1], r.args[2]);
        startDraft(r.name, m, key);
      }
      render();
    } else if (r.name === "compose") {
      if (state.draft?.key !== "new") {
        await leaveDraft();
        startDraft("new", null, "new");
      }
      render();
    } else if (r.name === "draft") {
      await openDraft(r.args[0], r.args[1]);
    } else if (r.name === "agents") {
      state.form = null;
      if (state.reveal && state.reveal.agent !== r.args[0]) state.reveal = null;
      if (r.args[0]) await loadAgent(r.args[0]);
      else { render(); await loadAgents(); }
    } else if (r.name === "approvals") {
      state.form = null;
      if (r.args[0]) await loadApproval(r.args[0]);
      else await loadApprovals();
    } else if (r.name === "log") {
      state.form = null;
      await loadLog();
    } else if (r.name === "settings" && (r.args[0] === "mailbox" || r.args[0] === "agent") && state.me.manage) {
      await openForm(r.args[0], r.args[1] || "new");
    } else if (r.name === "settings") {
      state.form = null;
      state.reveal = null;
      render();
      await loadSettings();
    } else {
      go("/inbox");
    }
  } catch (e) {
    toast(e.message);
  }
}

function tabs(r) {
  const tab = (href, name, label, active, badge) => h("a", { class: "tab", href, "aria-current": active ? "page" : null },
    h("span", { class: "tab-icon" }, icon(name), badge ? h("span", { class: "badge mono", "aria-label": tn(badge, "{n} email waits for your approval", "{n} emails wait for your approval") }, badge) : null), label);
  return h("nav", { class: "tabs", "aria-label": t("Sections") },
    tab("#/inbox", "inbox", t("Inbox"), LIST_VIEWS.includes(r.name) || r.name === "m"),
    tab("#/agents", "agents", t("Agents"), ["agents", "approvals", "log"].includes(r.name), state.pendingApprovals),
    tab("#/settings", "settings", t("Settings"), r.name === "settings"));
}

function render() {
  const root = document.getElementById("app");
  const focused = document.activeElement?.id;
  const sel = focused && document.activeElement.selectionStart;
  const scrolls = new Map([...document.querySelectorAll(".scroll[data-key]")].map((el) => [el.dataset.key, el.scrollTop]));
  root.replaceChildren();
  if (!state.authed) {
    document.body.dataset.view = "auth";
    root.append(authView());
    return;
  }
  if (!state.me) return;
  const r = route();
  let detail;
  if (r.name === "m") detail = messagePane();
  else if (COMPOSE_VIEWS.includes(r.name)) detail = composePane();
  else if (r.name === "agents") detail = r.args[0] ? agentPage() : agentsPane();
  else if (r.name === "log") detail = logPane();
  else if (r.name === "approvals") detail = r.args[0] ? approvalPage() : approvalsPane();
  else if (r.name === "settings" && r.args[0] === "mailbox") detail = mailboxPane();
  else if (r.name === "settings" && r.args[0] === "agent") detail = agentPane();
  else if (r.name === "settings") detail = settingsPane();
  else detail = state.view === "drafts" ? h("section", { class: "pane pane-detail" }, h("div", { class: "empty" }, t("Choose a draft to continue."))) : messagePane();
  document.body.dataset.view = ["agents", "approvals", "log", "settings"].includes(r.name) ? "page" :
    r.name === "m" || COMPOSE_VIEWS.includes(r.name) ? "detail" : "list";
  document.body.dataset.selecting = state.selecting ? "1" : "";
  root.append(h("div", { class: "shell" }, sidebar(r), listPane(), detail), tabs(r));
  if (state.drawer && !WIDE.matches) {
    root.append(h("div", { class: "scrim", onClick: () => { state.drawer = false; render(); } }), sidebar(r, true));
  }
  // Re-rendering replaces the nodes; keep the scroll positions and the caret.
  document.querySelectorAll(".scroll[data-key]").forEach((el) => { if (scrolls.get(el.dataset.key)) el.scrollTop = scrolls.get(el.dataset.key); });
  if (focused) {
    const el = document.getElementById(focused);
    if (el) { el.focus({ preventScroll: true }); if (sel !== undefined && sel !== null && el.setSelectionRange) try { el.setSelectionRange(sel, sel); } catch (_) {} }
  }
}

// ── boot ──────────────────────────────────────────────────────────────────

async function boot() {
  await setLanguage(storedLang());
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/app/sw.js", { scope: "/app/" }).catch(() => {});
  window.addEventListener("hashchange", onRoute);
  WIDE.addEventListener("change", render);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && state.drawer) { state.drawer = false; render(); } });
  // The row that saw a long press start is gone after the redraw: watch the release here.
  const released = releaseGesture;
  document.addEventListener("pointerup", released, true);
  document.addEventListener("pointercancel", released, true);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      // iOS may close a backgrounded app without warning: keep what was typed.
      if (state.draft?.dirty) saveDraft(state.draft);
      return;
    }
    if (state.authed) { refreshCounts(); if (LIST_VIEWS.includes(route().name) && state.view !== "drafts") loadList(true); }
  });
  try {
    const s = await api("/auth/state");
    state.authed = s.authenticated;
    state.hasPasskeys = s.has_passkeys;
    state.setupCode = s.setup_code;
    if (state.authed) await loadMe();
  } catch (e) {
    toast(e.message);
  }
  onRoute();
}

export { onRoute, render, boot };
