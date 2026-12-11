import { clock, dayLabel, h, state } from "./core.js";
import { loadActivity } from "./data.js";
import { t } from "./i18n.js";
import { menuButton } from "./list.js";

function describe(e) {
  const to = (e.to || []).join(", ");
  if (e.outcome === "denied") {
    const action = { delete_message: t("Not allowed to delete."), send: t("Not allowed to send."), mark_seen: t("Not allowed to mark messages.") }[e.action];
    return [t("{agent} was blocked", { agent: e.agent }),
      e.reason === "not_found" ? t("Tried to use a mailbox outside its permission.") :
      e.reason === "from_address" ? t("Tried to send with a sender that isn't this mailbox's.") :
      action || t("Not allowed to {action}.", { action: e.action })];
  }
  if (e.outcome === "error") return [t("{agent}: {action} failed", { agent: e.agent, action: e.action }), t("The mail server refused.")];
  if (e.action === "send") return [t("{agent} sent an email", { agent: e.agent }), to ? t("To {who}.", { who: to }) : ""];
  if (e.action === "get_message") return [t("{agent} read a message", { agent: e.agent }), ""];
  if (e.action === "mark_seen") return [t("{agent} marked it as read", { agent: e.agent }), ""];
  if (e.action === "delete_message") return [t("{agent} moved it to the trash", { agent: e.agent }), e.moved_to ? t("Folder {folder}.", { folder: e.moved_to }) : ""];
  return [`${e.agent}: ${e.action}`, ""];
}

function agentsPane() {
  const kinds = [["all", t("Everything")], ["sent", t("Sends")], ["denied", t("Blocked")]];
  const events = state.activity || [];
  const groups = [];
  for (const e of events) {
    const label = dayLabel(e.ts);
    if (!groups.length || groups[groups.length - 1].label !== label) groups.push({ label, items: [] });
    groups[groups.length - 1].items.push(e);
  }
  return h("section", { class: "pane pane-detail", "aria-label": t("Agents") },
    h("header", { class: "hdr" },
      h("div", { class: "hdr-title" }, menuButton(), h("div", {}, h("h1", { class: "title" }, t("Agents")), h("div", { class: "sub" }, t("What each one read, marked and sent")))),
      h("div", { class: "seg", role: "group", "aria-label": t("Filter") }, kinds.map(([k, label]) =>
        h("button", { type: "button", class: "chip", "aria-pressed": state.actKind === k ? "true" : "false",
          onClick: () => { state.actKind = k; loadActivity(); } }, label)))),
    h("div", { class: "scroll ruled", "data-key": "agents" },
      state.activity === null ? h("div", { class: "empty" }, t("Loading…")) :
      !events.length ? h("div", { class: "empty" }, t("No activity yet.")) :
      groups.map((g) => [h("h2", { class: "day" }, g.label), g.items.map((e) => {
        const [what, detail] = describe(e);
        const kind = e.outcome === "denied" ? "denied" : e.action === "send" ? "sent" : "";
        const link = e.action === "get_message" && e.outcome === "ok" && e.uid && e.mailbox_name;
        return h(link ? "a" : "div", { class: `event ${kind}`, href: link ? `#/m/${encodeURIComponent(e.mailbox_name)}/${encodeURIComponent(e.uid)}` : null },
          h("span", { class: "mono time" }, clock(new Date(e.ts))),
          h("div", { class: "ev-body" },
            h("span", { class: "what" }, what), detail && h("span", { class: "ev-detail" }, detail),
            e.mailbox && h("span", { class: "mono" }, e.mailbox)));
      })]),
    ),
  );
}

// Settings are grouped the way a phone's are: a list of sections, each one its
// own page. On a computer the list stays on the left and the section opens
// beside it. #/settings/<key> names the section.

export { agentsPane };
