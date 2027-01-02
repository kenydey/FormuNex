/**
 * URL scheme whitelist for every dynamically-sourced href/src (audit 20270101 F10-01).
 *
 * Evidence / draft / connector URLs come from external retrieval and backend payloads, and React
 * does not block ``javascript:`` hrefs — a polluted URL would run script in the app origin on
 * click. Every render site must pass such URLs through here and render plain text (no link)
 * when this returns ``null``.
 *
 * Allowed: ``http:`` / ``https:`` / ``mailto:`` / ``tel:`` and same-origin relative references
 * (``/path``, ``#anchor``, ``?query``, ``./`` ``../`` and bare relative paths). Protocol-relative
 * ``//host`` (and its backslash spellings, which browsers also resolve off-origin) is rejected:
 * an external link must spell its scheme out. Everything else — ``javascript:``, ``data:``,
 * ``vbscript:``, ``file:``, unknown schemes — is rejected.
 *
 * The returned string is the cleaned URL that was validated (tab/CR/LF removed everywhere and
 * leading/trailing C0 controls + spaces trimmed, mirroring how browsers pre-process URLs), so
 * what renders is exactly what was checked: ``" java\tscript:…"`` cannot slip past the scheme
 * test and then be re-interpreted by the browser.
 */

const LINK_SCHEMES = new Set(["http", "https", "mailto", "tel"]);
const SCHEME_RE = /^([a-zA-Z][a-zA-Z0-9+.-]*):/;

function clean(url: string | null | undefined): string | null {
  if (typeof url !== "string") return null;
  const s = url.replace(/[\t\r\n]/g, "").replace(/^[\u0000-\u0020]+/, "").replace(/[\u0000-\u0020]+$/, "");
  return s || null;
}

function isProtocolRelative(s: string): boolean {
  return /^[/\\]{2}/.test(s);
}

/** Safe href for a link, or ``null`` when the URL must not render as a link. */
export function safeUrl(url: string | null | undefined): string | null {
  const s = clean(url);
  if (!s || isProtocolRelative(s)) return null;
  const scheme = SCHEME_RE.exec(s);
  if (scheme) return LINK_SCHEMES.has(scheme[1].toLowerCase()) ? s : null;
  return s; // relative reference: /path, #anchor, ?query, ./ ../ or a bare path
}

/**
 * Safe src for img/iframe media: like {@link safeUrl} for http(s)/relative, plus the object URLs
 * this app mints itself (``blob:`` PDF/label previews) and raster ``data:image/…`` payloads.
 * ``data:image/svg+xml`` stays out (script-bearing), as do ``mailto:``/``tel:`` (not media).
 */
export function safeMediaUrl(url: string | null | undefined): string | null {
  const s = clean(url);
  if (!s || isProtocolRelative(s)) return null;
  if (/^data:image\/(?:png|jpe?g|gif|webp);base64,/i.test(s)) return s;
  const scheme = SCHEME_RE.exec(s);
  if (scheme) {
    const name = scheme[1].toLowerCase();
    return name === "http" || name === "https" || name === "blob" ? s : null;
  }
  return s;
}

/**
 * Safe in-app router path (``/…`` only), for values that reach ``<Link to>`` / ``navigate()``
 * from persisted or cross-boundary state (task links, login return target, deep-link payloads).
 * Absolute URLs, protocol-relative hosts and scheme payloads return ``null``.
 */
export function safeInternalPath(url: string | null | undefined): string | null {
  const s = clean(url);
  if (!s || !s.startsWith("/") || isProtocolRelative(s) || s.includes("\\")) return null;
  return s;
}

/** First candidate that passes {@link safeUrl} (e.g. OA PDF → landing page → alt), else ``null``. */
export function firstSafeUrl(...urls: (string | null | undefined)[]): string | null {
  for (const u of urls) {
    const s = safeUrl(u);
    if (s) return s;
  }
  return null;
}
