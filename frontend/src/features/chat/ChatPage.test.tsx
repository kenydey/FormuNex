import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App } from "antd";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const call = vi.fn();
const postSse = vi.fn();
vi.mock("@/api/client", () => ({ call: (...a: unknown[]) => call(...a), ApiError: class extends Error {} }));
vi.mock("@/app/session", () => ({ useSession: () => ({ can: () => true }) }));
vi.mock("@/api/stream", () => ({ postSse: (...a: unknown[]) => postSse(...a) }));
vi.mock("@/shared/Markdown", () => ({ Markdown: ({ content }: { content: string }) => <div>{content}</div> }));
vi.mock("@/shared/StructureSvg", () => ({ StructureSvg: ({ smiles }: { smiles: string }) => <code>{smiles}</code> }));

import "@/app/i18n";
import ChatPage from "./ChatPage";
import { CitationAnswer } from "./CitationAnswer";
import { ErrorBoundary } from "./ErrorBoundary";

function wrap(ui: React.ReactNode, path = "/knowledge/chat") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <App>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/knowledge/chat" element={ui} />
            <Route path="/knowledge/chat/:sessionId" element={ui} />
          </Routes>
        </MemoryRouter>
      </App>
    </QueryClientProvider>,
  );
}

let webGateOn = false;
let chemGateOn = false;
let sessionContext: { web_search?: boolean; mode?: string } | null = null;

beforeEach(() => {
  webGateOn = false;
  chemGateOn = false;
  sessionContext = null;
  call.mockReset();
  postSse.mockReset();
  call.mockImplementation(async (method: string, path: string) => {
    if (path.startsWith("/api/session/list")) return { sessions: [{ session_id: "chat-old", history_count: 2, has_context: false, title: "旧会话" }] };
    if (path === "/api/skills") return { skills: [{ id: "summarize", kind: "chat_skill", title: "总结", summary: "", icon: "", enabled: true }] };
    if (path === "/api/kb/sources") return { sources: [] };
    if (path === "/api/session/save") return { ok: "1" };
    if (path === "/api/settings/env-flags") return { flags: [
      { attr: "chat_web_search_enabled", value: webGateOn },
      { attr: "chat_chem_mode_enabled", value: chemGateOn },
      { attr: "chat_composer_plus_enabled", value: true },
    ] };
    if (path.startsWith("/api/session/load/")) return {
      history: [{ id: "u1", role: "user", content: "旧问题" }, { id: "a1", role: "assistant", content: "旧回答" }],
      context: sessionContext,
    };
    if (path.startsWith("/api/settings/wiki-chat-mode") || path.startsWith("/api/research/rag")) throw new Error("n/a");
    throw new Error(`unexpected ${method} ${path}`);
  });
});

describe("ChatPage", () => {
  it("streams an answer with citations and saves the session", async () => {
    postSse.mockImplementation(async (_p: string, body: { question: string; chat_session_id: string }, onEvent: (e: unknown) => void) => {
      expect(body.question).toBe("防腐机理？");
      expect(body.chat_session_id).toMatch(/^chat-/);
      onEvent({ type: "phase", phase: "retrieval" });
      onEvent({ type: "token", delta: "磷酸锌" });
      onEvent({ type: "done", answer: "磷酸锌钝化 [^1]", kb_chunks_used: 2,
        citations: [{ source: "kb", identifier: "kb:S1#c0", title: "专利 A", snippet: "片段", relevance: 0.9, page: 5 }] });
    });
    wrap(<ChatPage />);
    expect(await screen.findByText("旧会话")).toBeInTheDocument();
    fireEvent.change(screen.getByTestId("chat-draft-input"), { target: { value: "防腐机理？" } });
    fireEvent.click(screen.getByTestId("chat-send"));
    expect(await screen.findByTestId("citation-chips")).toBeInTheDocument();
    expect(screen.getByText(/知识库 ×/)).toBeInTheDocument();
    await waitFor(() => expect(call).toHaveBeenCalledWith("POST", "/api/session/save", expect.objectContaining({ title: "防腐机理？" })));
  });

  it("picks a skill from the / menu instead of sending", async () => {
    wrap(<ChatPage />);
    const input = await screen.findByTestId("chat-draft-input");
    fireEvent.change(input, { target: { value: "/sum" } });
    expect(await screen.findByText("/summarize")).toBeInTheDocument();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(postSse).not.toHaveBeenCalled();
    expect(screen.getByTestId("composer-selection-chips")).toHaveTextContent("/summarize");
  });
});

describe("ErrorBoundary", () => {
  it("shows the fallback with the error message", () => {
    const Boom = () => {
      throw new Error("kaboom");
    };
    vi.spyOn(console, "error").mockImplementation(() => undefined);
    render(<ErrorBoundary><Boom /></ErrorBoundary>);
    expect(screen.getByText("kaboom")).toBeInTheDocument();
    expect(screen.getByText("界面发生错误")).toBeInTheDocument();
  });
});

describe("ChatPage web search (batch 2)", () => {
  it("hides the slider while the deployment gate is off", async () => {
    wrap(<ChatPage />);
    expect(await screen.findByText("旧会话")).toBeInTheDocument();
    expect(screen.getByTestId("chat-deep")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-web-search")).not.toBeInTheDocument();
  });

  it("renders the slider default-off, sends web_search, and shows status + web citation", async () => {
    webGateOn = true;
    const meta = { requested: true, performed: true, provider: "Tavily", result_count: 1, cited_count: 1,
      date_min: "2026-12-20", date_max: "2026-12-20" };
    postSse.mockImplementation(async (_p: string, body: { web_search: boolean }, onEvent: (e: unknown) => void) => {
      expect(body.web_search).toBe(true);
      onEvent({ type: "phase", phase: "web_search" });
      onEvent({ type: "step", id: "phase:web_search", title: "web_search_done", status: "done", detail: "Tavily · 1" });
      onEvent({ type: "phase", phase: "retrieval" });
      onEvent({ type: "meta", kb_used: 0, web_search: meta });
      onEvent({ type: "token", delta: "最新价" });
      onEvent({ type: "done", answer: "最新价 [^1]", web_search: meta,
        notices: [{ code: "web_search_performed", message: "后端文案" }],
        citations: [{ source: "Tavily", identifier: "https://www.example.com/price", title: "价格页",
          snippet: "片段", relevance: 0.9, pub_date: "2026-12-20" }] });
    });
    wrap(<ChatPage />);
    const slider = await screen.findByTestId("chat-web-search");
    expect(slider).toHaveAttribute("aria-checked", "false");
    fireEvent.click(slider);
    expect(await screen.findByTestId("chat-web-search-chip")).toBeInTheDocument();
    fireEvent.change(screen.getByTestId("chat-draft-input"), { target: { value: "最新价格？" } });
    fireEvent.click(screen.getByTestId("chat-send"));
    expect(await screen.findByTestId("chat-web-status")).toHaveTextContent("本轮已联网搜索（Tavily，1 条，日期 2026-12-20）");
    expect(screen.getByTestId("chat-web-search-meta")).toHaveTextContent("联网 · Tavily · 1 条");
    expect(screen.getByTestId("citation-chips")).toHaveTextContent("网页 · 2026-12-20");
    await waitFor(() => expect(call).toHaveBeenCalledWith("POST", "/api/session/save",
      expect.objectContaining({ context: { web_search: true, mode: "chat" } })));
  });

  it("restores the per-session slider state from session context", async () => {
    webGateOn = true;
    sessionContext = { web_search: true };
    wrap(<ChatPage />, "/knowledge/chat/chat-old");
    expect(await screen.findByText("旧回答")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("chat-web-search")).toHaveAttribute("aria-checked", "true"));
  });

  it("shows the empty notice as a warning", async () => {
    webGateOn = true;
    postSse.mockImplementation(async (_p: string, _b: unknown, onEvent: (e: unknown) => void) => {
      onEvent({ type: "done", answer: "知识库回答", citations: [],
        web_search: { requested: true, performed: true, result_count: 0, degraded_reason: "empty" },
        notices: [{ code: "web_search_empty", message: "后端文案" }] });
    });
    wrap(<ChatPage />);
    fireEvent.click(await screen.findByTestId("chat-web-search"));
    fireEvent.change(screen.getByTestId("chat-draft-input"), { target: { value: "最新价格？" } });
    fireEvent.click(screen.getByTestId("chat-send"));
    expect(await screen.findByTestId("chat-notice")).toHaveTextContent("联网未找到相关结果，本轮仅用知识库回答");
  });
});

describe("CitationAnswer web cards (batch 2)", () => {
  it("grades web vs KB cards with provider, domain and date / date-unknown", () => {
    render(
      <MemoryRouter>
        <CitationAnswer
          content={"甲 [^1] 乙 [^2] 丙 [^3]\n\n[^1]: 网页一\n\n[^2]: 网页二\n\n[^3]: 知识库一"}
          citations={[
            { source: "Tavily", identifier: "https://www.example.com/a", title: "网页标题", snippet: "s1",
              relevance: 0.9, pub_date: "2026-12-20" },
            { source: "DuckDuckGo", identifier: "https://news.example.org/b", title: "无日期网页", snippet: "s2",
              relevance: 0.8, pub_date: null },
            { source: "kb", identifier: "kb:S1#c0", title: "专利 A", snippet: "s3", relevance: 0.9, page: 5 },
          ]}
        />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("citation-web-tag-1")).toHaveTextContent("网页 · Tavily");
    expect(screen.getByTestId("citation-web-domain-1")).toHaveTextContent("example.com");
    expect(screen.getByTestId("citation-web-date-1")).toHaveTextContent("2026-12-20");
    expect(screen.getByTestId("citation-web-tag-2")).toHaveTextContent("网页 · DuckDuckGo");
    expect(screen.getByTestId("citation-web-date-2")).toHaveTextContent("日期未知");
    expect(screen.getByTestId("citation-card-3")).toHaveTextContent("知识库");
    expect(screen.getByRole("link", { name: "网页标题" })).toHaveAttribute("href", "https://www.example.com/a");
  });

  it("never renders a javascript:/data: evidence URL as a link (F10-01)", () => {
    const { container } = render(
      <MemoryRouter>
        <CitationAnswer
          content={"甲 [^1] 乙 [^2]\n\n[^1]: 恶意一\n\n[^2]: 恶意二"}
          citations={[
            { source: "Tavily", identifier: "x1", title: "恶意标题一", snippet: "s1", relevance: 0.9,
              url: "javascript:alert(1)" },
            { source: "Tavily", identifier: "x2", title: "恶意标题二", snippet: "s2", relevance: 0.8,
              url: "data:text/html,<script>alert(1)</script>" },
          ]}
        />
      </MemoryRouter>,
    );
    expect(screen.queryByRole("link", { name: "恶意标题一" })).toBeNull();
    expect(screen.queryByRole("link", { name: "恶意标题二" })).toBeNull();
    expect(screen.getByText("恶意标题一")).toBeInTheDocument();
    for (const a of container.querySelectorAll("a")) {
      expect(a.getAttribute("href") ?? "").not.toMatch(/^(javascript|data):/i);
    }
  });
});

describe("ChatPage chem mode (form B batch 1)", () => {
  it("hides the chem switch and chip while the deployment gate is off", async () => {
    wrap(<ChatPage />);
    expect(await screen.findByText("旧会话")).toBeInTheDocument();
    expect(screen.getByTestId("chat-deep")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-chem-mode")).not.toBeInTheDocument();
    expect(screen.queryByTestId("chat-chem-mode-chip")).not.toBeInTheDocument();
  });

  it("toggles chem mode, sends mode=chem, saves it in session context, and renders the tool card", async () => {
    chemGateOn = true;
    postSse.mockImplementation(async (_p: string, body: { mode: string }, onEvent: (e: unknown) => void) => {
      expect(body.mode).toBe("chem");
      onEvent({ type: "phase", phase: "tools" });
      onEvent({ type: "tool_start", name: "mol_descriptors", label: "计算分子描述符", args: { smiles: "CCO" } });
      onEvent({ type: "tool_result", name: "mol_descriptors", ok: true, summary: "MW=46.07, LogP=-0.0014, TPSA=20.23" });
      onEvent({ type: "token", delta: "乙醇" });
      onEvent({ type: "done", answer: "乙醇分子量 46.07", citations: [] });
    });
    wrap(<ChatPage />);
    const slider = await screen.findByTestId("chat-chem-mode");
    expect(slider).toHaveAttribute("aria-checked", "false");
    fireEvent.click(slider);
    expect(await screen.findByTestId("chat-chem-mode-chip")).toHaveTextContent("化学");
    fireEvent.change(screen.getByTestId("chat-draft-input"), { target: { value: "乙醇的分子量？" } });
    fireEvent.click(screen.getByTestId("chat-send"));
    const card = await screen.findByTestId("chat-tool-card-mol_descriptors");
    expect(card).toHaveTextContent("分子描述符");
    expect(card).toHaveTextContent("CCO");
    expect(card).toHaveTextContent("46.07");
    expect(card).toHaveTextContent("来源：RDKit 本地计算");
    await waitFor(() => expect(call).toHaveBeenCalledWith("POST", "/api/session/save",
      expect.objectContaining({ context: { web_search: false, mode: "chem" } })));
  });

  it("restores chem mode from session context; closing the chip returns to plain Q&A", async () => {
    chemGateOn = true;
    sessionContext = { mode: "chem" };
    wrap(<ChatPage />, "/knowledge/chat/chat-old");
    expect(await screen.findByText("旧回答")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("chat-chem-mode")).toHaveAttribute("aria-checked", "true"));
    const chip = await screen.findByTestId("chat-chem-mode-chip");
    fireEvent.click(chip.querySelector(".ant-tag-close-icon")!);
    await waitFor(() => expect(screen.getByTestId("chat-chem-mode")).toHaveAttribute("aria-checked", "false"));
    expect(screen.queryByTestId("chat-chem-mode-chip")).not.toBeInTheDocument();
  });

  it("does not send chem while the gate is off, even for a restored chem session", async () => {
    sessionContext = { mode: "chem" };
    postSse.mockImplementation(async (_p: string, body: { mode: string }, onEvent: (e: unknown) => void) => {
      expect(body.mode).toBe("chat");
      onEvent({ type: "done", answer: "普通回答", citations: [] });
    });
    wrap(<ChatPage />, "/knowledge/chat/chat-old");
    expect(await screen.findByText("旧回答")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-chem-mode")).not.toBeInTheDocument();
    fireEvent.change(screen.getByTestId("chat-draft-input"), { target: { value: "继续" } });
    fireEvent.click(screen.getByTestId("chat-send"));
    expect(await screen.findByText("普通回答")).toBeInTheDocument();
  });
});
