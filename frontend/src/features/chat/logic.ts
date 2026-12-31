/** Pure helpers of the Q&A chat and the shell banners (unit-tested in logic.test.ts). */
import type { ThinkingStep } from "@/api/stream";
import type { ChatMessage, ChatStreamEvent, Evidence, PlatformHealth, ToolCardData, WebSearchMeta } from "./types";

// ── Citations ──────────────────────────────────────────────────────────────────────────────────────────────────────

export interface CitationAnchor {
  id: string;
  title: string;
  snippet: string;
  url?: string;
  page?: number | null;
  sourceId?: string | null;
  /** Raw backend ``Evidence.source`` (``kb`` / ``Tavily`` / ``SerpAPI (web)`` …). */
  source?: string;
  /** True for generic web-search hits (see ``isWebEvidence``). */
  web?: boolean;
  /** Hostname of the web hit (``www.`` stripped), when it has a URL. */
  domain?: string | null;
  /** ISO publication date when known; null renders as 日期未知 for web hits. */
  pubDate?: string | null;
}

const WEB_SOURCE_MARKERS = ["tavily", "duckduckgo", "duck", "internet", "(web)"];

/**
 * Generic web-search evidence — same criterion as backend
 * ``chat_web_search.is_web_evidence`` (substring markers on ``source``,
 * CNIPA (web) exempt: patent content, not a web page). SerpAPI Scholar /
 * Patents carry no ``(web)`` marker and stay non-web.
 */
export function isWebEvidence(ev: Pick<Evidence, "source">): boolean {
  const src = (ev.source || "").toLowerCase();
  if (src.includes("cnipa")) return false;
  return WEB_SOURCE_MARKERS.some((m) => src.includes(m));
}

/** Hostname behind a web hit URL/identifier (null when unparsable). */
export function webDomain(ev: Pick<Evidence, "url" | "identifier">): string | null {
  const raw = ev.url || (ev.identifier?.startsWith("http") ? ev.identifier : "");
  if (!raw) return null;
  try {
    return new URL(raw).hostname.replace(/^www\./, "") || null;
  } catch {
    return null;
  }
}

export interface FootnoteEntry { id: string; content: string; anchor?: CitationAnchor }

const CITATION_MARKER_RE = /\[\^\d+\]/;
const FOOTNOTE_START_RE = /^\[\^\d+\]:\s*/m;

/** Split an answer carrying backend ``[^n]`` markers into body + footnotes; null when it has no markers. */
export function splitCitationMarkdown(content: string): { answer: string; footnotes: string } | null {
  if (!CITATION_MARKER_RE.test(content)) return null;
  const fnStart = content.search(FOOTNOTE_START_RE);
  if (fnStart >= 0) return { answer: content.slice(0, fnStart).trimEnd(), footnotes: content.slice(fnStart).trim() };
  return { answer: content, footnotes: "" };
}

/** KB source id behind an evidence identifier (``kb:<id>#c3`` from chunks, ``<id>#<node>`` from PageIndex). */
export function kbSourceId(ev: Pick<Evidence, "source" | "identifier">): string | null {
  const id = ev.identifier || "";
  if (id.startsWith("kb:")) return id.slice(3).split("#")[0] || null;
  if (ev.source === "kb_pageindex") return id.split("#")[0] || null;
  return null;
}

/** Evidence[] (1-indexed, as the answer's ``[^n]``) → footnote anchors. */
export function evidenceToAnchors(citations?: Evidence[] | null): CitationAnchor[] {
  return (citations ?? []).map((c, i) => {
    const id = String(i + 1);
    const url = c.url || (c.identifier?.startsWith("http") ? c.identifier : undefined);
    return { id, title: c.title || c.identifier || c.source || `#${id}`, snippet: c.snippet || "", url: url || undefined,
      page: c.page ?? null, sourceId: kbSourceId(c), source: c.source, web: isWebEvidence(c),
      domain: webDomain(c), pubDate: c.pub_date ?? null };
  });
}

export function parseFootnotes(footnotes: string, anchors: CitationAnchor[]): FootnoteEntry[] {
  const entries: FootnoteEntry[] = [];
  let currentId: string | null = null;
  let current: string[] = [];
  const flush = () => {
    if (currentId !== null) {
      const id = currentId;
      entries.push({ id, content: current.join("\n").trim(), anchor: anchors.find((a) => a.id === id) });
    }
    currentId = null;
    current = [];
  };
  for (const raw of footnotes.split("\n")) {
    const line = raw.trimEnd();
    const m = /^\[\^(\d+)\]:\s*(.*)$/.exec(line);
    if (m) {
      flush();
      currentId = m[1];
      current = m[2] ? [m[2]] : [];
    } else if (currentId !== null) {
      if (!line.trim()) flush(); // a blank line ends the footnote
      else current.push(line);
    }
  }
  flush();
  return entries;
}

export const PH_OPEN = "";
export const PH_CLOSE = "";

/**
 * Replace ``[^n]`` outside code (fenced, indented, inline) with private-use placeholders so the Markdown parser leaves
 * them alone; ``rehypeCitationRefs`` turns them back into superscript links.
 */
export function maskCitationMarkers(answer: string): { text: string; ids: string[] } {
  const ids: string[] = [];
  const maskOne = (s: string) => s.replace(/\[\^(\d+)\]/g, (_m, id: string) => {
    ids.push(id);
    return `${PH_OPEN}${ids.length - 1}${PH_CLOSE}`;
  });
  const maskInline = (line: string) => {
    const parts: string[] = [];
    const re = /(`+)[^`\n]*?\1/g;
    let last = 0;
    let m: RegExpExecArray | null;
    while ((m = re.exec(line))) {
      parts.push(maskOne(line.slice(last, m.index)), m[0]);
      last = m.index + m[0].length;
    }
    parts.push(maskOne(line.slice(last)));
    return parts.join("");
  };
  const OPEN = /^(\s*)(`{3,}|~{3,})(.*)$/;
  const CLOSE = /^(\s*)(`{3,}|~{3,})\s*$/;
  const out: string[] = [];
  let fenceChar: string | null = null;
  let fenceLen = 0;
  let prevBlank = true;
  let prevIndent = false;
  for (const line of answer.split("\n")) {
    if (fenceChar) {
      out.push(line);
      const m = CLOSE.exec(line);
      if (m && m[2][0] === fenceChar && m[2].length >= fenceLen) fenceChar = null;
      prevBlank = prevIndent = false;
      continue;
    }
    const open = OPEN.exec(line);
    if (open) {
      fenceChar = open[2][0];
      fenceLen = open[2].length;
      out.push(line);
      prevBlank = prevIndent = false;
      continue;
    }
    if (/^(?: {4}|\t)/.test(line) && (prevBlank || prevIndent) && line.trim()) {
      out.push(line);
      prevBlank = false;
      prevIndent = true;
      continue;
    }
    prevIndent = false;
    prevBlank = line.trim() === "";
    out.push(maskInline(line));
  }
  return { text: out.join("\n"), ids };
}

interface HastNode { type: string; tagName?: string; value?: string; properties?: Record<string, unknown>; children?: HastNode[] }

/** rehype attacher: placeholders → ``<sup><a href="#fn-n">[n]</a></sup>`` (skipping pre/code). */
export function rehypeCitationRefs(ids: string[]): () => (tree: HastNode) => void {
  const tokenRe = new RegExp(`(${PH_OPEN}\\d+${PH_CLOSE})`, "g");
  const singleRe = new RegExp(`^${PH_OPEN}(\\d+)${PH_CLOSE}$`);
  const walk = (node: HastNode): void => {
    if (node.type === "element" && (node.tagName === "pre" || node.tagName === "code")) return;
    if (!Array.isArray(node.children)) return;
    const next: HastNode[] = [];
    for (const child of node.children) {
      if (child.type === "text" && typeof child.value === "string") {
        const parts = child.value.split(tokenRe);
        if (parts.length === 1) {
          next.push(child);
          continue;
        }
        for (const part of parts) {
          const m = singleRe.exec(part);
          if (m) {
            const refId = ids[Number(m[1])];
            next.push({ type: "element", tagName: "sup", properties: { className: ["fx-cite"] }, children: [
              { type: "element", tagName: "a", properties: { href: `#fn-${refId}`, className: ["fx-cite-link"], dataRef: refId },
                children: [{ type: "text", value: `[${refId}]` }] },
            ] });
          } else if (part) next.push({ type: "text", value: part });
        }
      } else {
        walk(child);
        next.push(child);
      }
    }
    node.children = next;
  };
  return () => (tree: HastNode) => walk(tree);
}

// ── Composer tokens ────────────────────────────────────────────────────────────────────────────────────────────────

/** Trailing ``/skill`` or ``@source`` token being typed: the picker filters on ``query``; ``before`` is the rest. */
export function trailingToken(draft: string, prefix: "/" | "@"): { active: boolean; query: string; before: string } {
  const re = prefix === "/" ? /(^|\s)\/([a-zA-Z0-9_-]*)$/ : /(^|\s)@([^\s@]*)$/;
  const m = draft.match(re);
  if (!m) return { active: false, query: "", before: draft };
  const token = m[2] || "";
  return { active: true, query: token.toLowerCase(), before: draft.slice(0, draft.length - token.length - 1) };
}

// ── Stream reducer ─────────────────────────────────────────────────────────────────────────────────────────────────

const closeRunning = (steps: ThinkingStep[], to: "done" | "error"): ThinkingStep[] =>
  steps.map((s) => (s.status === "running" ? { ...s, status: to } : s));

function upsert(steps: ThinkingStep[], step: ThinkingStep): ThinkingStep[] {
  const i = steps.findIndex((s) => s.id === step.id);
  if (i < 0) return [...steps, step];
  const copy = steps.slice();
  copy[i] = { ...copy[i], ...step };
  return copy;
}

/**
 * Final title/status/detail of the ``phase:web_search`` step from the turn's
 * web meta (performed / empty / failed); null when web search was not
 * requested or the deployment gate is off (no step, no noise). The backend
 * emits the same step live before the plan; meta/done re-apply it so the
 * count shown is the final merged ``result_count``.
 */
export function webStepFromMeta(meta: WebSearchMeta | null | undefined):
  { title: string; status: "done" | "error"; detail?: string } | null {
  if (!meta?.requested || meta.degraded_reason === "disabled") return null;
  if (meta.degraded_reason === "failed" || meta.degraded_reason === "timeout") {
    return { title: "web_search_failed", status: "error" };
  }
  if (meta.degraded_reason === "empty" || meta.degraded_reason === "empty_query" || !meta.performed) {
    return { title: "web_search_empty", status: "done" };
  }
  return { title: "web_search_done", status: "done", detail: `${meta.provider || "web"} · ${meta.result_count ?? 0}` };
}

function applyWebMeta(steps: ThinkingStep[], meta: WebSearchMeta | null | undefined): ThinkingStep[] {
  const step = webStepFromMeta(meta);
  if (!step) return steps;
  return upsert(steps, { id: "phase:web_search", kind: "stage", ...step });
}

/**
 * Apply one SSE frame to the streaming assistant message. Steps hold phase ids as titles (``retrieval``, ``tools``,
 * ``answering``, ``claims``, ``web_search``) — the UI translates them — and tool labels for tool calls.
 */
export function applyChatEvent(m: ChatMessage, ev: ChatStreamEvent): ChatMessage {
  const steps = m.steps ?? [];
  switch (ev.type) {
    case "phase": {
      const next = upsert(closeRunning(steps, "done"), { id: `phase:${ev.phase}`, kind: "stage", title: ev.phase, status: "running" });
      return { ...m, phase: ev.phase, toolStatus: ev.phase === "answering" || ev.phase === "claims" ? null : m.toolStatus, steps: next };
    }
    case "meta":
      return { ...m, kbChunksUsed: ev.kb_used, sourceCount: ev.source_count, rewrittenQuery: ev.rewritten_query ?? null,
        webSearch: ev.web_search ?? m.webSearch ?? null, steps: applyWebMeta(steps, ev.web_search) };
    case "tool_start": {
      const id = `tool:${ev.name}:${steps.filter((s) => s.kind === "tool").length}`;
      return { ...m, phase: "tools", toolStatus: ev.label || ev.name,
        steps: [...steps, { id, kind: "tool", title: ev.label || ev.name, status: "running" }],
        toolCards: [...(m.toolCards ?? []), { id, name: ev.name, label: ev.label ?? null, args: ev.args ?? null }] };
    }
    case "tool_result": {
      const idx = [...steps].reverse().findIndex((s) => s.kind === "tool" && s.status === "running" && s.id.startsWith(`tool:${ev.name}:`));
      const next = steps.slice();
      if (idx >= 0) {
        const i = steps.length - 1 - idx;
        next[i] = { ...next[i], status: ev.ok ? "done" : "error", detail: ev.summary };
      }
      const cards = (m.toolCards ?? []).slice();
      const ci = [...cards].reverse().findIndex((c) => c.name === ev.name && c.ok === undefined);
      const done: ToolCardData = { id: `tool:${ev.name}:${cards.length}`, name: ev.name, ok: ev.ok,
        summary: ev.summary ?? null, data: ev.data ?? null };
      if (ci >= 0) {
        const i = cards.length - 1 - ci;
        cards[i] = { ...cards[i], ok: ev.ok, summary: ev.summary ?? null, data: ev.data ?? null };
      } else cards.push(done);
      return { ...m, steps: next, toolCards: cards, toolStatus: ev.ok ? m.toolStatus : `✕ ${ev.name}` };
    }
    case "token": {
      const hasAnswering = steps.some((s) => s.id === "phase:answering");
      const next = hasAnswering ? steps : upsert(closeRunning(steps, "done"), { id: "phase:answering", kind: "stage", title: "answering", status: "running" });
      return { ...m, content: m.content + ev.delta, steps: next };
    }
    case "step":
      return { ...m, steps: upsert(steps, { id: ev.id, kind: "stage", title: ev.title, status: ev.status, detail: ev.detail }) };
    case "done": {
      const perm = ev.mcp_permission_required;
      return {
        ...m,
        content: ev.answer ?? m.content,
        streaming: false,
        phase: undefined,
        toolStatus: null,
        steps: closeRunning(applyWebMeta(steps, ev.web_search), "done"),
        citations: ev.citations ?? [],
        kbChunksUsed: ev.kb_chunks_used ?? m.kbChunksUsed ?? 0,
        rewrittenQuery: ev.rewritten_query ?? m.rewrittenQuery ?? null,
        reviewRunId: ev.reviewer_fix && typeof ev.reviewer_fix === "object" ? ev.reviewer_fix.run_id ?? null : null,
        sourcedClaims: Array.isArray(ev.sourced_claims) ? ev.sourced_claims : null,
        clarification: ev.clarification && typeof ev.clarification === "object" ? ev.clarification : null,
        evidenceProvenance: ev.evidence_provenance && typeof ev.evidence_provenance === "object" ? ev.evidence_provenance : null,
        notices: Array.isArray(ev.notices) ? ev.notices : null,
        webSearch: ev.web_search ?? m.webSearch ?? null,
        mcpPermission: perm?.server_id && perm.tool_name ? perm : null,
      };
    }
    case "error":
      return { ...m, streaming: false, phase: undefined, toolStatus: null, steps: closeRunning(steps, "error"), error: ev.message };
    default:
      return m;
  }
}

// ── Tool cards (形态 B 批 1) ───────────────────────────────────────────────────────────────────────────────────────

/**
 * Provenance of each chem tool's numbers, as an i18n suffix
 * (``chat.tool.source.<suffix>``), from the backend tool descriptions in
 * ``chat_chem_tools.openai_tool_schemas``. Tools with mixed/unknown
 * provenance (chemical_profile, safety_flags, explosive_check,
 * synthetic_accessibility) are absent on purpose: the card then shows the
 * tool name without inventing a source. A structured ``data.source`` from
 * the backend overrides this map.
 */
const TOOL_SOURCE: Record<string, string> = {
  name_to_smiles: "pubchem",
  name_to_cas: "pubchem",
  func_groups: "rdkit",
  mol_descriptors: "rdkit",
  mol_similarity: "rdkit",
  validate_smiles: "rdkit",
  patent_check: "molbloom",
  substructure_search: "materials",
  scaffold_substitutes: "materials",
  surechembl_lookup: "surechembl",
  surechembl_similar: "surechembl",
  surechembl_search: "surechembl",
  hsp_compatibility: "hsp",
  name_to_structure: "opsin",
  sds_consistency_check: "sds_consistency",
  recognize_structure: "ocsr",
};

export interface ToolCardRow { key: string; value: string }
export interface ToolCardHit { name: string; smiles?: string; similarity?: number }
export interface ToolCardView {
  /** SMILES to depict (result first, then call args), de-duplicated, ≤ 2. */
  smiles: string[];
  /** Key numeric/text rows, values verbatim from the tool return. */
  rows: ToolCardRow[];
  groups: string[];
  hits: ToolCardHit[];
  warnings: string[];
  /** i18n suffix for the source label, a raw backend ``data.source``, or null. */
  source: string | null;
  /** True when the summary text is not already represented by rows/groups/hits/SMILES. */
  showSummary: boolean;
}

const asRecord = (v: unknown): Record<string, unknown> | null =>
  v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
const asText = (v: unknown): string | null => (typeof v === "string" && v.trim() ? v.trim() : null);

/**
 * Derive a tool card's display model. Structured ``data`` (when the backend
 * sends it) wins field by field; otherwise the current backend summary
 * formats (``summarize_tool_result``: ``MW=…, LogP=…, TPSA=…`` /
 * ``SMILES=…`` / ``官能团: …``) and the ``tool_start`` args (``smiles`` /
 * ``smiles_a`` / ``smiles_b``) supply the depiction and numeric rows.
 * Anything unparsed degrades to showing the summary text as-is.
 */
export function toolCardView(card: ToolCardData): ToolCardView {
  const data = asRecord(card.data);
  const args = asRecord(card.args);
  const summary = card.summary ?? "";
  const smiles: string[] = [];
  const addSmiles = (v: unknown) => {
    const s = asText(v);
    if (s && !smiles.includes(s) && smiles.length < 2) smiles.push(s);
  };
  const rows: ToolCardRow[] = [];
  const addRow = (key: string, v: unknown) => {
    if (typeof v === "number" && Number.isFinite(v)) rows.push({ key, value: String(v) });
    else if (typeof v === "boolean") rows.push({ key, value: String(v) });
    else if (asText(v)) rows.push({ key, value: asText(v)! });
  };
  let groups: string[] = [];
  let hits: ToolCardHit[] = [];
  let warnings: string[] = [];

  if (data) {
    // Backend whitelist (chat_chem_tools.structured_tool_data): scalars
    // smiles/cas/similarity/patented/explosive/valid/roundtrip_ok/
    // atom_count/ring_count/sa_score/tier (image_sha is an internal ref,
    // not displayed), dicts properties/safety/profile/result, lists
    // func_groups/hits/alternatives/results/warnings.
    addSmiles(data.smiles ?? data.canonical_smiles);
    for (const k of ["cas", "similarity", "patented", "explosive", "valid", "roundtrip_ok",
      "atom_count", "ring_count", "sa_score", "tier", "inchikey", "validated"]) addRow(k, data[k]);
    const props = asRecord(data.properties);
    if (props) for (const [k, v] of Object.entries(props)) addRow(k, v);
    const safety = asRecord(data.safety);
    if (safety) for (const [k, v] of Object.entries(safety)) addRow(k, v);
    for (const dictKey of ["profile", "result"]) {
      const d = asRecord(data[dictKey]);
      if (!d) continue;
      addSmiles(d.smiles);
      if (!rows.some((r) => r.key === "cas")) addRow("cas", d.cas);
      const name = asText(d.name) ?? asText(d.title);
      if (name) hits.push({ name, smiles: asText(d.smiles) ?? undefined });
    }
    const hsp = asRecord(data.hsp);
    if (hsp && Array.isArray(hsp.results)) {
      for (const r of hsp.results.slice(0, 10)) {
        const rec = asRecord(r);
        const name = rec && asText(rec.name);
        if (rec && name && typeof rec.red === "number") {
          rows.push({ key: name, value: `RED=${rec.red} (${asText(rec.verdict) ?? ""})` });
        }
      }
      if (hsp.estimate === true) warnings.push("模型估算，非实测");
    }
    const sds = asRecord(data.sds_consistency);
    if (sds) {
      const errors = Array.isArray(sds.errors) ? sds.errors : [];
      const warns = Array.isArray(sds.warnings) ? sds.warnings : [];
      rows.push({ key: "errors", value: String(errors.length) });
      rows.push({ key: "warnings", value: String(warns.length) });
      for (const f of [...errors, ...warns].slice(0, 10)) {
        const rec = asRecord(f);
        const msg = rec && asText(rec.message);
        if (msg) warnings.push(msg);
      }
    }
    if (Array.isArray(data.warnings)) warnings = [...warnings, ...data.warnings.filter((w): w is string => !!asText(w))];
    if (Array.isArray(data.func_groups)) groups = data.func_groups.filter((g): g is string => !!asText(g));
    const rawHits = [data.hits, data.alternatives, data.results].find(Array.isArray) as unknown[] | undefined;
    if (rawHits) {
      hits = [...hits, ...rawHits.slice(0, 5).flatMap((h) => {
        const r = asRecord(h);
        const name = r && (asText(r.name) ?? asText(r.title));
        if (!r || !name) return [];
        return [{ name, smiles: asText(r.smiles) ?? undefined,
          similarity: typeof r.similarity === "number" ? r.similarity : undefined }];
      })];
    }
  }
  if (!rows.length && summary) {
    // mol_descriptors summary: "MW=<mol_wt>, LogP=<logp>, TPSA=<tpsa>"
    const mw = /MW=([^,\s]+)/.exec(summary)?.[1];
    const logp = /LogP=([^,\s]+)/.exec(summary)?.[1];
    const tpsa = /TPSA=([^,\s]+)/.exec(summary)?.[1];
    if (mw && mw !== "None") rows.push({ key: "mol_wt", value: mw });
    if (logp && logp !== "None") rows.push({ key: "logp", value: logp });
    if (tpsa && tpsa !== "None") rows.push({ key: "tpsa", value: tpsa });
  }
  if (!groups.length && summary.startsWith("官能团: ")) {
    const rest = summary.slice("官能团: ".length).trim();
    if (rest && rest !== "无") groups = rest.split(/,\s*/).filter(Boolean);
  }
  if (!smiles.length && summary) addSmiles(/SMILES=(\S+)/.exec(summary)?.[1]);
  if (args) {
    addSmiles(args.smiles);
    addSmiles(args.smiles_a);
    addSmiles(args.smiles_b);
  }
  const represented = rows.length > 0 || groups.length > 0 || hits.length > 0
    || (smiles.length > 0 && /SMILES=\S+/.test(summary));
  return {
    smiles, rows, groups, hits, warnings,
    source: asText(data?.source) ?? TOOL_SOURCE[card.name] ?? null,
    showSummary: !!summary && (card.ok === false || !represented),
  };
}

/** Last turns sent as ``history`` (backend: ≤ 12 turns, ≤ 8000 chars each). */
export function historyForRequest(messages: ChatMessage[], max = 6) {
  return messages
    .filter((m) => !m.streaming && m.content && !m.error)
    .slice(-max)
    .map((m) => ({ role: m.role, content: m.content.slice(0, 8000), citations: m.citations ?? [] }));
}

/** What /api/session/save stores (dropping the in-flight placeholder). */
export function serializeHistory(messages: ChatMessage[]): Record<string, unknown>[] {
  return messages.filter((m) => !m.streaming && m.content).map((m) => {
    const { streaming: _s, phase: _p, toolStatus: _t, ...rest } = m;
    void _s; void _p; void _t;
    return rest as unknown as Record<string, unknown>;
  });
}

let seq = 0;
export const newId = (prefix = "m") => `${prefix}-${Date.now().toString(36)}-${(seq++).toString(36)}`;

/** Messages of a loaded session (tolerates legacy rows without ids). */
export function restoreHistory(raw: unknown): ChatMessage[] {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((r): r is Record<string, unknown> => !!r && typeof r === "object" && typeof (r as { content?: unknown }).content === "string"
      && ((r as { role?: unknown }).role === "user" || (r as { role?: unknown }).role === "assistant"))
    .map((r) => ({ ...(r as unknown as ChatMessage), id: typeof r.id === "string" ? r.id : newId(), streaming: false }));
}

export function sessionTitle(messages: ChatMessage[]): string {
  const first = messages.find((m) => m.role === "user")?.content.trim() ?? "";
  return first.slice(0, 80);
}

// ── Deep mode (PageIndex) ──────────────────────────────────────────────────────────────────────────────────────────

// ── Banners ────────────────────────────────────────────────────────────────────────────────────────────────────────

export type InfraIssue = { code: "database" | "broker" | "pdf" | "generic"; hint?: string };

/** /health → none | degraded (with reasons). */
export function infraState(h: PlatformHealth | null | undefined): { level: "none" | "degraded"; issues: InfraIssue[] } {
  if (!h) return { level: "none", issues: [] };
  if (h.status === "ok") return { level: "none", issues: [] };
  const issues: InfraIssue[] = [];
  if (h.database && !h.database.ok) issues.push({ code: "database" });
  if (h.task_broker?.required && !h.task_broker.reachable) issues.push({ code: "broker" });
  if (h.parsers && h.parsers.pdf === false) issues.push({ code: "pdf" });
  if (!issues.length) issues.push({ code: "generic" });
  return { level: "degraded", issues };
}

/** /health unreachable is itself a degraded state. */
export const UNREACHABLE_HEALTH: PlatformHealth = {
  status: "degraded", database: { ok: false, scheme: "unknown" }, task_broker: { required: true, reachable: false }, parsers: {},
};

export type DegradedReason = "llm_key" | "online_deps";

export function degradedReasons(settings: { key_set?: boolean } | null | undefined,
  status: Record<string, { available?: boolean }> | null | undefined): DegradedReason[] {
  const out: DegradedReason[] = [];
  if (settings && settings.key_set === false) out.push("llm_key");
  if (status && ["literature", "internet"].some((k) => status[k] && !status[k].available)) out.push("online_deps");
  return out;
}

// ── Tasks ──────────────────────────────────────────────────────────────────────────────────────────────────────────

/** Progress as a percentage; the backend reports 0..1 but tolerate 0..100. */
export const progressPct = (p: number | null | undefined) => {
  const v = Number(p ?? 0);
  if (!Number.isFinite(v) || v <= 0) return 0;
  return Math.min(100, Math.round(v <= 1 ? v * 100 : v));
};

/** A mutation result that enqueued a background task (HTTP 202 ``AsyncTaskAccepted``). */
export function acceptedTaskId(data: unknown): string | null {
  if (!data || typeof data !== "object") return null;
  const id = (data as { task_id?: unknown }).task_id;
  return typeof id === "string" && id ? id : null;
}

/** Stage 1 / SR-023: a 503 that still hands back a task id (``X-FormuNex-Task-Id``).

Duck-typed on purpose: callers see whatever error class the call layer
threw (real ``ApiError`` in production, a mock in tests). A 503 without
the header is a plain failure — only a headed 503 enters task polling,
so a blind resubmit can never duplicate the work the 503 was hiding. */
export function taskIdFrom503Error(err: unknown): string | null {
  if (!err || typeof err !== "object") return null;
  const e = err as { status?: unknown; taskId?: unknown };
  if (e.status !== 503 || typeof e.taskId !== "string" || !e.taskId) return null;
  return e.taskId;
}
