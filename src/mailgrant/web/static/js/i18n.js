// ── language ──────────────────────────────────────────────────────────────

// English is the source and the fallback: t() looks the English text up in
// the active language's file. A plural is found by its singular form and
// holds one entry per Intl.PluralRules category. A "context|" prefix tells
// apart two texts that are the same in English (Read the verb, Read the state).
const LANGS = { en: "English", "pt-BR": "Português (Brasil)", es: "Español", fr: "Français", "zh-CN": "简体中文" };
let lang = "en";
let strings = {};
const warned = new Set();

const fill = (text, vars) => (vars ? text.replace(/\{(\w+)\}/g, (all, k) => (k in vars ? String(vars[k]) : all)) : text);

function missing(text) {
  if (lang === "en" || warned.has(text)) return;
  warned.add(text);
  console.warn(`[i18n] missing ${lang}: ${text}`);
}

function t(text, vars) {
  const s = lang === "en" ? null : strings[text];
  if (lang !== "en" && typeof s !== "string") missing(text);
  return fill(typeof s === "string" ? s : text.replace(/^[a-z]+\|/, ""), vars);
}

function tn(n, one, many, vars = {}) {
  const all = { n: n.toLocaleString(lang), ...vars };
  const forms = lang === "en" ? null : strings[one];
  if (lang !== "en" && (!forms || typeof forms !== "object")) missing(one);
  if (!forms || typeof forms !== "object") return fill(n === 1 ? one : many, all);
  // CLDR files 0 under "one" in Portuguese, but people write "0 mensagens".
  const cat = n === 0 && lang === "pt-BR" ? "other" : new Intl.PluralRules(lang).select(n);
  return fill(forms[cat] ?? forms.other, all);
}

// The explicit choice when there is one, else the first browser language we have.
function pickLang(choice) {
  if (choice && LANGS[choice]) return choice;
  for (const l of navigator.languages?.length ? navigator.languages : [navigator.language || "en"]) {
    const x = l.toLowerCase();
    if (x.startsWith("en")) return "en";
    if (x.startsWith("pt")) return "pt-BR";
    if (x.startsWith("es")) return "es";
    if (x.startsWith("fr")) return "fr";
    if (x.startsWith("zh")) return "zh-CN";
  }
  return "en";
}

// Kept on the device too, so the sign-in screen speaks the right language.
function storedLang() {
  try { return localStorage.getItem("mailgrant.lang") || ""; } catch (_) { return ""; }
}

async function setLanguage(choice) {
  try { choice ? localStorage.setItem("mailgrant.lang", choice) : localStorage.removeItem("mailgrant.lang"); } catch (_) { /* private mode */ }
  const next = pickLang(choice);
  if (next !== "en") {
    try {
      const res = await fetch(`/app/static/i18n/${next}.json`);
      if (!res.ok) throw new Error(res.status);
      strings = await res.json();
    } catch (_) {
      return; // keep the current language rather than show half a page
    }
  } else strings = {};
  lang = next;
  warned.clear();
  document.documentElement.lang = lang;
}

export { LANGS, lang, t, tn, pickLang, storedLang, setLanguage };
