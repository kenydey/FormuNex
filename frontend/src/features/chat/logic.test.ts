import { describe, expect, it } from "vitest";
import {
  acceptedTaskId, applyChatEvent, degradedReasons, evidenceToAnchors, historyForRequest, infraState, isWebEvidence, kbSourceId,
  maskCitationMarkers, taskIdFrom503Error, parseFootnotes, PH_CLOSE, PH_OPEN, progressPct, restoreHistory, splitCitationMarkdown,
  toolCardView, trailingToken, webDomain, webStepFromMeta,
} from "./logic";
import type { ChatMessage, ChatStreamEvent } from "./types";

describe("citations", () => {
  it("splits body and footnotes", () => {
    expect(splitCitationMarkdown("plain")).toBeNull();
    expect(splitCitationMarkdown("A [^1].\n\n[^1]: src one")).toEqual({ answer: "A [^1].", footnotes: "[^1]: src one" });
  });

  it("masks markers outside code only", () => {
    const { text, ids } = maskCitationMarkers("x [^1] `a [^2]`\n```\n[^3]\n```\ny [^4]");
    expect(ids).toEqual(["1", "4"]);
    expect(text).toContain("`a [^2]`");
    expect(text).toContain("[^3]");
    expect(text).toContain(`${PH_OPEN}0${PH_CLOSE}`);
  });

  it("parses footnotes and ends one on a blank line", () => {
    const anchors = evidenceToAnchors([{ source: "kb", identifier: "kb:S1#c2", title: "Doc", snippet: "s", relevance: 1, page: 3 }]);
    const fns = parseFootnotes("[^1]: first\ncont\n\nbody\n[^2]: second", anchors);
    expect(fns.map((f) => [f.id, f.content])).toEqual([["1", "first\ncont"], ["2", "second"]]);
    expect(fns[0].anchor?.sourceId).toBe("S1");
    expect(fns[0].anchor?.page).toBe(3);
  });

  it("finds the KB source behind an evidence id", () => {
    expect(kbSourceId({ source: "patent", identifier: "kb:abc#c1" })).toBe("abc");
    expect(kbSourceId({ source: "kb_pageindex", identifier: "abc#0012" })).toBe("abc");
    expect(kbSourceId({ source: "uspto", identifier: "US123" })).toBeNull();
  });
});

describe("composer tokens", () => {
  it("detects a trailing /skill or @source token", () => {
    expect(trailingToken("hello /sum", "/")).toEqual({ active: true, query: "sum", before: "hello " });
    expect(trailingToken("a/b", "/").active).toBe(false);
    expect(trailingToken("see @专利", "@")).toEqual({ active: true, query: "专利", before: "see " });
  });
});

describe("stream reducer", () => {
  const start: ChatMessage = { id: "a", role: "assistant", content: "", streaming: true, steps: [] };
  const run = (evs: ChatStreamEvent[]) => evs.reduce(applyChatEvent, start);

  it("builds the thinking timeline and the final message", () => {
    const m = run([
      { type: "phase", phase: "retrieval" },
      { type: "meta", kb_used: 3, source_count: 5, rewritten_query: "q2" },
      { type: "tool_start", name: "pubchem", label: "PubChem" },
      { type: "tool_result", name: "pubchem", ok: false, summary: "timeout" },
      { type: "token", delta: "Hel" },
      { type: "token", delta: "lo" },
      { type: "done", answer: "Hello [^1]", citations: [], reviewer_fix: { run_id: "r1" }, notices: [{ code: "x", message: "m" }],
        mcp_permission_required: { server_id: "s", tool_name: "t" } },
    ]);
    expect(m.streaming).toBe(false);
    expect(m.content).toBe("Hello [^1]");
    expect(m.kbChunksUsed).toBe(3);
    expect(m.reviewRunId).toBe("r1");
    expect(m.mcpPermission?.tool_name).toBe("t");
    expect(m.steps?.map((s) => [s.title, s.status])).toEqual([["retrieval", "done"], ["PubChem", "error"], ["answering", "done"]]);
  });

  it("marks running steps as failed on error", () => {
    const m = run([{ type: "phase", phase: "retrieval" }, { type: "error", message: "检索失败" }]);
    expect(m.error).toBe("检索失败");
    expect(m.steps?.[0].status).toBe("error");
  });

  it("sends only finished turns as history", () => {
    const msgs: ChatMessage[] = [
      { id: "1", role: "user", content: "q" }, { id: "2", role: "assistant", content: "a", citations: [] },
      { id: "3", role: "assistant", content: "", streaming: true },
    ];
    expect(historyForRequest(msgs)).toEqual([{ role: "user", content: "q", citations: [] }, { role: "assistant", content: "a", citations: [] }]);
  });

  it("restores legacy session rows", () => {
    const r = restoreHistory([{ role: "user", content: "q" }, { role: "x", content: "?" }, null]);
    expect(r).toHaveLength(1);
    expect(r[0].id).toBeTruthy();
  });
});

describe("deep mode evidence", () => {
  it("classifies /health", () => {
    expect(infraState({ status: "ok" }).level).toBe("none");
    const d = infraState({ status: "degraded", database: { ok: false, scheme: "sqlite" }, task_broker: { required: true, reachable: false }, parsers: { pdf: false } });
    expect(d.issues.map((i) => i.code)).toEqual(["database", "broker", "pdf"]);
    expect(infraState({ status: "degraded" }).issues[0].code).toBe("generic");
  });

  it("lists offline reasons", () => {
    expect(degradedReasons({ key_set: false }, { literature: { available: false }, patents: { available: false } })).toEqual(["llm_key", "online_deps"]);
    expect(degradedReasons(undefined, { internet: { available: true } })).toEqual([]);
  });

  it("reads progress and accepted tasks", () => {
    expect(progressPct(0.42)).toBe(42);
    expect(progressPct(55)).toBe(55);
    expect(progressPct(null)).toBe(0);
    expect(acceptedTaskId({ task_id: "t1", stream_url: "/x" })).toBe("t1");
    expect(acceptedTaskId({ id: 1 })).toBeNull();
  });

  it("reads a task id only from a headed 503", () => {
    expect(taskIdFrom503Error({ status: 503, taskId: "t9" })).toBe("t9");
    expect(taskIdFrom503Error({ status: 503 })).toBeNull();
    expect(taskIdFrom503Error({ status: 500, taskId: "t9" })).toBeNull();
    expect(taskIdFrom503Error({ status: 503, taskId: "" })).toBeNull();
    expect(taskIdFrom503Error(null)).toBeNull();
  });
});

describe("web search (batch 2)", () => {
  it("classifies web evidence with the backend criterion (CNIPA exempt)", () => {
    expect(isWebEvidence({ source: "Tavily" })).toBe(true);
    expect(isWebEvidence({ source: "SerpAPI (web)" })).toBe(true);
    expect(isWebEvidence({ source: "DuckDuckGo" })).toBe(true);
    expect(isWebEvidence({ source: "Internet" })).toBe(true);
    expect(isWebEvidence({ source: "CNIPA (web)" })).toBe(false);
    expect(isWebEvidence({ source: "SerpAPI Scholar" })).toBe(false);
    expect(isWebEvidence({ source: "kb" })).toBe(false);
    expect(isWebEvidence({ source: "" })).toBe(false);
  });

  it("extracts the domain and carries date/source into anchors", () => {
    expect(webDomain({ url: "https://www.example.com/a?x=1", identifier: "" })).toBe("example.com");
    expect(webDomain({ url: null, identifier: "https://news.example.org/b" })).toBe("news.example.org");
    expect(webDomain({ url: null, identifier: "kb:1#c0" })).toBeNull();
    const [a] = evidenceToAnchors([{ source: "Tavily", identifier: "https://www.example.com/a", title: "T",
      snippet: "s", relevance: 0.9, pub_date: "2026-12-20" }]);
    expect(a.web).toBe(true);
    expect(a.domain).toBe("example.com");
    expect(a.pubDate).toBe("2026-12-20");
    expect(a.source).toBe("Tavily");
  });

  it("maps web meta to the three step states", () => {
    expect(webStepFromMeta(null)).toBeNull();
    expect(webStepFromMeta({ requested: true, performed: false, result_count: 0, degraded_reason: "disabled" })).toBeNull();
    expect(webStepFromMeta({ requested: true, performed: true, provider: "Tavily", result_count: 5 }))
      .toEqual({ title: "web_search_done", status: "done", detail: "Tavily · 5" });
    expect(webStepFromMeta({ requested: true, performed: true, result_count: 0, degraded_reason: "empty" })?.title)
      .toBe("web_search_empty");
    expect(webStepFromMeta({ requested: true, performed: false, result_count: 0, degraded_reason: "timeout" }))
      .toEqual({ title: "web_search_failed", status: "error" });
  });

  it("tracks the live web step through phase/step/meta/done", () => {
    const start: ChatMessage = { id: "a", role: "assistant", content: "", streaming: true, steps: [] };
    const meta = { requested: true, performed: true, provider: "Tavily", result_count: 4, cited_count: 1,
      date_min: "2026-12-20", date_max: "2026-12-20" };
    const m = ([
      { type: "phase", phase: "web_search" },
      { type: "step", id: "phase:web_search", title: "web_search_done", status: "done", detail: "Tavily · 5" },
      { type: "phase", phase: "retrieval" },
      { type: "meta", kb_used: 1, web_search: meta },
      { type: "token", delta: "答" },
      { type: "done", answer: "答 [^1]", citations: [], web_search: meta,
        notices: [{ code: "web_search_performed", message: "x" }] },
    ] as ChatStreamEvent[]).reduce(applyChatEvent, start);
    expect(m.webSearch?.provider).toBe("Tavily");
    // meta/done 以最终合并条数（4）覆盖预搜 step 的搜到条数（5）。
    expect(m.steps?.find((x) => x.id === "phase:web_search"))
      .toMatchObject({ title: "web_search_done", status: "done", detail: "Tavily · 4" });
    expect(m.steps?.map((x) => x.title)).toEqual(["web_search_done", "retrieval", "answering"]);
  });

  it("shows the empty state from meta alone (no live step)", () => {
    const start: ChatMessage = { id: "a", role: "assistant", content: "", streaming: true, steps: [] };
    const m = applyChatEvent(start, { type: "meta", kb_used: 0,
      web_search: { requested: true, performed: true, result_count: 0, degraded_reason: "empty" } });
    expect(m.steps?.[0]).toMatchObject({ id: "phase:web_search", title: "web_search_empty", status: "done" });
  });
});

describe("tool cards (chem mode batch 1)", () => {
  const start: ChatMessage = { id: "a", role: "assistant", content: "", streaming: true, steps: [] };

  it("captures tool_start args and tool_result into a card", () => {
    const m = ([
      { type: "tool_start", name: "mol_descriptors", label: "计算分子描述符", args: { smiles: "CCO" } },
      { type: "tool_result", name: "mol_descriptors", ok: true, summary: "MW=46.07, LogP=-0.0014, TPSA=20.23" },
      { type: "done", answer: "乙醇", citations: [] },
    ] as ChatStreamEvent[]).reduce(applyChatEvent, start);
    expect(m.toolCards).toHaveLength(1);
    expect(m.toolCards?.[0]).toMatchObject({ name: "mol_descriptors", ok: true, args: { smiles: "CCO" } });
    // Card survives session serialization (plain JSON fields only).
    expect(JSON.parse(JSON.stringify(m.toolCards))).toEqual(m.toolCards);
  });

  it("derives depiction + numeric rows from args and the descriptor summary, verbatim", () => {
    const view = toolCardView({ id: "t", name: "mol_descriptors", ok: true,
      args: { smiles: "CCO" }, summary: "MW=46.07, LogP=-0.0014, TPSA=20.23" });
    expect(view.smiles).toEqual(["CCO"]);
    expect(view.rows).toEqual([
      { key: "mol_wt", value: "46.07" },
      { key: "logp", value: "-0.0014" },
      { key: "tpsa", value: "20.23" },
    ]);
    expect(view.source).toBe("rdkit");
    expect(view.showSummary).toBe(false);
  });

  it("parses SMILES and functional groups out of summaries", () => {
    expect(toolCardView({ id: "t", name: "name_to_smiles", ok: true, args: { name: "ethanol" },
      summary: "SMILES=CCO" })).toMatchObject({ smiles: ["CCO"], source: "pubchem", showSummary: false });
    expect(toolCardView({ id: "t", name: "recognize_structure", ok: true,
      summary: "识别 SMILES=CC(=O)O" }).smiles).toEqual(["CC(=O)O"]);
    const fg = toolCardView({ id: "t", name: "func_groups", ok: true, args: { smiles: "CCO" },
      summary: "官能团: alcohol, ether" });
    expect(fg.groups).toEqual(["alcohol", "ether"]);
    expect(fg.smiles).toEqual(["CCO"]);
    expect(toolCardView({ id: "t", name: "func_groups", ok: true, summary: "官能团: 无" }).groups).toEqual([]);
  });

  it("prefers structured data when the backend sends it", () => {
    const view = toolCardView({ id: "t", name: "mol_descriptors", ok: true, args: { smiles: "CCO" },
      summary: "MW=46.07, LogP=-0.0014, TPSA=20.23",
      data: { smiles: "CCO", properties: { mol_wt: 46.07, logp: -0.0014, tpsa: 20.23, hbd: 1, hba: 1 },
        source: "rdkit" } });
    expect(view.rows).toContainEqual({ key: "hbd", value: "1" });
    expect(view.rows).toHaveLength(5);
    const hits = toolCardView({ id: "t", name: "scaffold_substitutes", ok: true, args: { smiles: "c1ccccc1" },
      summary: "scaffold_substitutes 完成",
      data: { hits: [{ name: "甲苯", smiles: "Cc1ccccc1", similarity: 0.83 }] } });
    expect(hits.hits).toEqual([{ name: "甲苯", smiles: "Cc1ccccc1", similarity: 0.83 }]);
    expect(hits.source).toBe("materials");
    expect(hits.showSummary).toBe(false);
    // Backend whitelist scalars/dicts/lists (structured_tool_data).
    const sa = toolCardView({ id: "t", name: "synthetic_accessibility", ok: true, args: { smiles: "CCO" },
      summary: "synthetic_accessibility 完成", data: { sa_score: 1.2, tier: "easy", warnings: ["估算值"] } });
    expect(sa.rows).toEqual([{ key: "sa_score", value: "1.2" }, { key: "tier", value: "easy" }]);
    expect(sa.warnings).toEqual(["估算值"]);
    expect(sa.showSummary).toBe(false);
    const patent = toolCardView({ id: "t", name: "patent_check", ok: true, args: { smiles: "CCO" },
      summary: "patent_check 完成", data: { patented: true } });
    expect(patent.rows).toEqual([{ key: "patented", value: "true" }]);
    expect(patent.source).toBe("molbloom");
    const hsp = toolCardView({ id: "t", name: "hsp_compatibility", ok: true,
      summary: "HSP 相容性（模型估算）: 最佳 s1 RED=1.0（borderline），共 1 项",
      data: { hsp: { estimate: true, results: [{ name: "s1", red: 1.0, verdict: "borderline" }] } } });
    expect(hsp.rows).toEqual([{ key: "s1", value: "RED=1 (borderline)" }]);
    expect(hsp.warnings).toEqual(["模型估算，非实测"]);
    expect(hsp.source).toBe("hsp");
    expect(hsp.showSummary).toBe(false);
    const opsin = toolCardView({ id: "t", name: "name_to_structure", ok: true,
      summary: "OPSIN SMILES=CCCCOCCO（RDKit 校验通过）",
      data: { smiles: "CCCCOCCO", inchikey: "POAOYUHQDCAZBD-UHFFFAOYSA-N",
        source: "opsin", validated: true } });
    expect(opsin.smiles).toEqual(["CCCCOCCO"]);
    expect(opsin.rows).toEqual([
      { key: "inchikey", value: "POAOYUHQDCAZBD-UHFFFAOYSA-N" },
      { key: "validated", value: "true" },
    ]);
    expect(opsin.source).toBe("opsin");
    const sds = toolCardView({ id: "t", name: "sds_consistency_check", ok: true,
      summary: "SDS 一致性校验: 错误 1 项、警告 1 项",
      data: { sds_consistency: { ok: false,
        errors: [{ code: "unknown_h_code", message: "H 代码不在 GB 30000 词表中：H999" }],
        warnings: [{ code: "pictogram_missing", message: "H314 应带象形图 GHS05" }] } } });
    expect(sds.rows).toEqual([{ key: "errors", value: "1" }, { key: "warnings", value: "1" }]);
    expect(sds.warnings).toEqual(["H 代码不在 GB 30000 词表中：H999", "H314 应带象形图 GHS05"]);
    expect(sds.source).toBe("sds_consistency");
  });

  it("degrades to the summary text for counts, failures and unknown tools", () => {
    expect(toolCardView({ id: "t", name: "surechembl_search", ok: true,
      summary: "SureChEMBL 命中 3 条" })).toMatchObject({ source: "surechembl", showSummary: true });
    expect(toolCardView({ id: "t", name: "mol_descriptors", ok: false, args: { smiles: "??" },
      summary: "mol_descriptors 失败: 描述符计算失败" }).showSummary).toBe(true);
    const unknown = toolCardView({ id: "t", name: "some_mcp_tool", ok: true, summary: "some_mcp_tool 完成" });
    expect(unknown).toMatchObject({ smiles: [], rows: [], source: null, showSummary: true });
  });

  it("depicts both sides of a similarity call", () => {
    const view = toolCardView({ id: "t", name: "mol_similarity", ok: true,
      args: { smiles_a: "CCO", smiles_b: "CCCO" }, summary: "mol_similarity 完成" });
    expect(view.smiles).toEqual(["CCO", "CCCO"]);
    expect(view.showSummary).toBe(true);
  });
});
