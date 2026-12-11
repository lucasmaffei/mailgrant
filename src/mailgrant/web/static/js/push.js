import { api, b64urlToBytes, isIOS, standalone, state, toast } from "./core.js";
import { t } from "./i18n.js";
import { render } from "./main.js";

// ── push ──────────────────────────────────────────────────────────────────

async function enablePush() {
  try {
    if (isIOS() && !standalone()) throw new Error(t("Add it to the Home Screen and open it from the icon."));
    const perm = await Notification.requestPermission();
    if (perm !== "granted") throw new Error(t("Notifications are blocked in the device settings."));
    const reg = await navigator.serviceWorker.ready;
    const { key } = await api("/push/key");
    const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64urlToBytes(key) });
    await api("/push/subscribe", { method: "POST", body: sub.toJSON() });
    state.push.subscribed = true;
    toast(t("Notifications are on for this device."));
  } catch (e) {
    toast(e.message);
  }
  render();
}

async function disablePush() {
  const reg = await navigator.serviceWorker.getRegistration("/app/");
  const sub = reg && (await reg.pushManager.getSubscription());
  if (sub) {
    await api("/push/unsubscribe", { method: "POST", body: { endpoint: sub.endpoint } }).catch(() => {});
    await sub.unsubscribe();
  }
  state.push.subscribed = false;
  render();
}

export { enablePush, disablePush };
