import type { ThinkingStep } from "@/api/stream";

/** One retrieved snippet with its citation (backend ``domain.schemas.Evidence``). */
export interface Evidence {
  source: string;
  identifier: string;
  title: string;
  snippet: string;
  relevance: number;
  url?: string | null;
  url_alt?: string | null;
  page?: number | null;
  page_end?: number | null;
  is_seed_corpus?: boolean;
  /** Publication date (ISO ``YYYY-MM-DD``) when the provider supplied one; web hits may lack it. */
  pub_date?: string | null;
  pub_year?: number | null;
}

/** Per-turn web-search outcome (backend ``chat_web_search`` meta; null when not requested). */
export interface WebSearchMeta {
  requested: boolean;
  performed: boolean;
  provider?: string | null;
  result_count: number;
  cited_count?: number;
  cached?: boolean;
  date_min?: string | null;
  date_max?: string | null;
  date_approx?: boolean;
  degraded_reason?: string | null;
  latency_ms?: number | null;
}

export interface ChatNotice { code: string; message: string }

export interface SourcedClaim {
  text: string;
  chunk_ids: string[];
  confidence: number;
  status: "supported" | "weak" | "unsupported";
  raw_verdict?: string | null;
  // 审核批 1：置信度被弱来源封顶时的封顶来源标记（wiki/web/wiki+web）。
  capped_by?: string | null;
}

export interface ClarificationOption {
  ambiguous_term: string;
  possible_meanings: string[];
  question: string;
  candidate_entity_ids?: string[];
}

export interface EvidenceProvenance { evidence_availability?: string; notes?: string[] }

export interface McpPermission { server_id: string; tool_name: string; session_id?: string | null }

export interface ChatDone {
  answer: string;
  citations?: Evidence[] | null;
  kb_chunks_used?: number | null;
  clarification?: ClarificationOption | null;
  rewritten_query?: string | null;
  sourced_claims?: SourcedClaim[] | null;
  evidence_provenance?: EvidenceProvenance | null;
  reviewer_fix?: { run_id?: string | null } | null;
  notices?: ChatNotice[] | null;
  mcp_permission_required?: McpPermission | null;
  data_sources?: string[] | null;
  web_search?: WebSearchMeta | null;
}

/**
 * One tool call rendered as a card (形态 B 批 1). ``args`` comes from the
 * ``tool_start`` frame, ``ok``/``summary`` from ``tool_result`` (``ok``
 * undefined while running). ``data`` is the structured tool payload when the
 * backend sends one (``tool_result.data``: smiles / cas / properties /
 * func_groups / similarity / hits / source …); until then the card derives
 * its structure depiction and numeric rows from ``args`` + the summary text
 * (see ``toolCardView`` in logic.ts) and degrades to the summary alone.
 */
export interface ToolCardData {
  id: string;
  name: string;
  label?: string | null;
  args?: Record<string, unknown> | null;
  ok?: boolean;
  summary?: string | null;
  data?: Record<string, unknown> | null;
}

/** Frames of POST /api/chat/stream, plus ``step`` frames the page emits itself (deep-mode PageIndex pre-pass). */
export type ChatStreamEvent =
  | { type: "phase"; phase: string }
  | { type: "meta"; kb_used: number; rewritten_query?: string | null; source_count?: number; mode?: string; web_search?: WebSearchMeta | null }
  | { type: "tool_start"; name: string; args?: Record<string, unknown>; label?: string }
  | { type: "tool_result"; name: string; ok: boolean; summary?: string; data?: Record<string, unknown> | null }
  | { type: "token"; delta: string }
  | ({ type: "done" } & ChatDone)
  | { type: "error"; message: string; code?: string }
  | { type: "step"; id: string; title: string; status: NonNullable<ThinkingStep["status"]>; detail?: string };

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  streaming?: boolean;
  phase?: string;
  toolStatus?: string | null;
  steps?: ThinkingStep[];
  toolCards?: ToolCardData[];
  citations?: Evidence[];
  kbChunksUsed?: number;
  sourceCount?: number;
  rewrittenQuery?: string | null;
  reviewRunId?: string | null;
  sourcedClaims?: SourcedClaim[] | null;
  clarification?: ClarificationOption | null;
  evidenceProvenance?: EvidenceProvenance | null;
  notices?: ChatNotice[] | null;
  webSearch?: WebSearchMeta | null;
  mcpPermission?: McpPermission | null;
  error?: string | null;
}

export interface SessionInfo {
  session_id: string;
  history_count: number;
  has_context: boolean;
  updated_at?: string | null;
  project_id?: string | null;
  title?: string | null;
}

export interface UnifiedSkill {
  id: string;
  kind: string;
  title: string;
  summary: string;
  icon: string;
  enabled: boolean;
  /** Playbooks: the action they start (recommend / doe / optimize / loop / deep_research …). */
  action?: string;
  when_to_use?: string;
  checklist?: { id: string; title: string }[];
}

export interface BuiltinConnector { id: string; display_name: string; description: string; enabled: boolean }
export interface McpServerConfig { id: string; command: string; enabled?: boolean }

export interface StructureHit { name: string; role: string; smiles?: string | null; similarity: number }
export interface StructureResult {
  recognized: boolean;
  smiles: string | null;
  hits: StructureHit[];
  confidence?: number | null;
  warnings: string[];
  error: string | null;
}

export interface PlatformHealth {
  status: "ok" | "degraded";
  database?: { ok: boolean; scheme: string };
  task_broker?: { required: boolean; reachable: boolean };
  parsers?: Record<string, boolean>;
}

export interface SessionPlan {
  plan_id: string;
  session_id: string;
  phases: { name: string; steps: { desc: string; status: string }[] }[];
  status: "pending" | "approved" | "rejected";
  created_at?: string;
  decided_at?: string | null;
  decided_by?: string | null;
}

export interface SessionPlanPendingItem { plan_id: string; session_id: string; created_at: number; phase_names: string[]; step_count: number }

export interface McpApprovalItem {
  request_id: number;
  server_id: string;
  tool_name: string;
  session_id?: string | null;
  project_id?: string | null;
  age_s?: number;
  arguments?: Record<string, unknown> | null;
}

export interface ReviewRunSummary {
  run_id: string;
  session_key?: string | null;
  project_id?: string | null;
  status?: string | null;
  outcome?: string | null;
  stale?: boolean | "unverified" | null;
  stale_reason?: string | null;
  warn_count?: number;
  fail_count?: number;
  unaddressed_count?: number;
  started_at?: number | null;
  finished_at?: number | null;
}

export interface ReviewRunDetail extends ReviewRunSummary {
  dispositions?: Record<string, { status?: string | null; reflag_count?: number; disposition?: string | null }> | null;
}

export interface ReviewChecklist {
  run_id: string;
  outcome: string | null;
  items: { id: string; category: string; statement: string; verdict: "pass" | "flagged" | "n_a"; reviewer_note: string }[];
  summary: { total: number; pass: number; flagged: number; n_a: number };
}

export interface RerunResult { review?: Record<string, unknown> | null; fix?: { run_id?: string | null } | null; final_answer?: string | null }

/** Q&A context needed to re-run an evidence audit. */
export interface ReviewContext { question: string; answer: string; citations?: unknown[]; projectId?: string | null }
