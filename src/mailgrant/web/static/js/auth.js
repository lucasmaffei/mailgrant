import { api, b64urlToBytes, bytesToB64url, go, route, state, toast } from "./core.js";
import { loadMe } from "./data.js";
import { t } from "./i18n.js";
import { onRoute, render } from "./main.js";

// ── passkeys ──────────────────────────────────────────────────────────────

function assertionJSON(cred) {
  return {
    id: cred.id,
    rawId: bytesToB64url(cred.rawId),
    type: cred.type,
    response: {
      clientDataJSON: bytesToB64url(cred.response.clientDataJSON),
      authenticatorData: bytesToB64url(cred.response.authenticatorData),
      signature: bytesToB64url(cred.response.signature),
      userHandle: cred.response.userHandle ? bytesToB64url(cred.response.userHandle) : null,
    },
    clientExtensionResults: cred.getClientExtensionResults(),
  };
}

async function signIn() {
  state.busy = true;
  render();
  try {
    const { challenge_id, options } = await api("/auth/login/options", { method: "POST" });
    const cred = await navigator.credentials.get({
      publicKey: {
        ...options,
        challenge: b64urlToBytes(options.challenge),
        allowCredentials: (options.allowCredentials || []).map((c) => ({ ...c, id: b64urlToBytes(c.id) })),
      },
    });
    await api("/auth/login/verify", { method: "POST", body: { challenge_id, credential: assertionJSON(cred) } });
    await afterSignIn();
  } catch (e) {
    toast(e.name === "NotAllowedError" ? t("Sign-in cancelled.") : e.message);
  } finally {
    state.busy = false;
    render();
  }
}

async function register(deviceName, code = state.invite) {
  state.busy = true;
  render();
  try {
    const { challenge_id, options } = await api("/auth/register/options", {
      method: "POST",
      body: { invite: code || "" },
    });
    const cred = await navigator.credentials.create({
      publicKey: {
        ...options,
        challenge: b64urlToBytes(options.challenge),
        user: { ...options.user, id: b64urlToBytes(options.user.id) },
        excludeCredentials: (options.excludeCredentials || []).map((c) => ({ ...c, id: b64urlToBytes(c.id) })),
      },
    });
    await api("/auth/register/verify", {
      method: "POST",
      body: {
        challenge_id,
        name: deviceName,
        credential: {
          id: cred.id,
          rawId: bytesToB64url(cred.rawId),
          type: cred.type,
          response: {
            clientDataJSON: bytesToB64url(cred.response.clientDataJSON),
            attestationObject: bytesToB64url(cred.response.attestationObject),
            transports: cred.response.getTransports ? cred.response.getTransports() : [],
          },
          clientExtensionResults: cred.getClientExtensionResults(),
        },
      },
    });
    state.invite = null;
    state.setupCode = false;
    toast(t("Passkey created."));
    await afterSignIn();
  } catch (e) {
    toast(e.name === "NotAllowedError" ? t("Setup cancelled.")
      : e.status === 403 ? (code === state.invite ? t("This invite is invalid, used or expired.") : t("Wrong setup code."))
      : e.message);
  } finally {
    state.busy = false;
    render();
  }
}

async function afterSignIn() {
  state.authed = true;
  state.hasPasskeys = true;
  await loadMe();
  if (route().name === "invite" || route().name === "") go("/inbox");
  else onRoute();
}

function guessDevice() {
  const ua = navigator.userAgent;
  if (/iPhone/.test(ua)) return "iPhone";
  if (/iPad/.test(ua)) return "iPad";
  if (/Android/.test(ua)) return "Android";
  if (/Macintosh/.test(ua)) return "Mac";
  if (/Windows/.test(ua)) return "Windows";
  return t("This device");
}

export { assertionJSON, signIn, register, guessDevice };
