import { describe, expect, it } from "vitest";
import {
  acceptedTaskId, applyChatEvent, degradedReasons, evidenceToAnchors, historyForRequest, infraState, isWebEvidence, kbSourceId,
  maskCitationMarkers, taskIdFrom503Error, parseFootnotes, PH_CLOSE, PH_OPEN, progressPct, restoreHistory, splitCitationMarkdown,
  trailingToken, webDomain, webStepFromMeta,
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
