// mailgrant web app. No framework, no build step: the server ships these
// files as they are. Everything that comes from mail is inserted as text
// (textContent), never as HTML. The one exception is an HTML body, which the
// server sanitizes and serves as its own document for a sandboxed iframe.
// Interface text goes through t(): English in the code, the other languages
// in static/i18n/<lang>.json.

import { boot } from "./js/main.js";

boot();
