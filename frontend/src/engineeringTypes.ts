import type { ChatTurn, Evidence } from './types';

export interface RunEvent {
  ordinal: number; agent: string; tool: string; success: boolean | null; summary: string;
  arguments: Record<string, unknown>; duration_ms: number | null; error?: string; reason?: string; route?: string; verdict?: string;
  result?: { status?: string; item_count?: number; missing_count?: number; object_id?: string; error?: string } | null;
}
export interface RunDetail {
  id: string; thread_id?: string; session_id?: string; status: string; created_at: string; runtime_version?: string;
  mode: string | null; error?: string; events: RunEvent[] | null; event_count: number | null;
  events_truncated?: boolean;
  usage: { model_calls: number | null; tool_calls: number | null; delegations: number | null };
  quality: { status: string | null; review_calls: number | null; revision_count: number | null };
  model_attempts: Array<{ ordinal: number; agent: string; stage: string; status: string; duration_ms: number }> | null;
  model_attempts_complete: boolean | null;
  context: { version?: string; input_estimated_tokens?: number; count_method?: string; candidate_count?: number; candidate_limit?: number;
    selected: Array<{ id: string; source_version: string; private_projection: boolean; invalidated_tools: string[]; reason: string }> | null;
    omitted_turn_ids: string[] | null; runtime_omitted_turn_ids: string[] | null;
    retrieval_sources: Array<{ id: string; source_id: string; source_version: string; collection: string; event_date: string; reason: string }> | null };
  notice: string;
}
export interface Architecture {
  kind: string; runtime: string; roles: Array<{ id: string; label: string; tools: string[]; guidance: string }>;
  confirmation: string; limits: Record<string, number>;
}
export interface EvaluationJob { id: string; status: string; mode: string; created_at?: string; error?: string; origin?: string; suite_id?: string; scenario_count?: number }
export interface EvaluationCatalog { suites: Array<{ id: string; title: string; description: string; scenario_count: number; scenarios: Array<{ id: string; title: string }> }> }
export interface EvaluationReport {
  at: string; mode: string; scope: string; sample_count: number; cost_cny: number | null;
  configuration: { controls: Record<string, string | number | boolean | null>; techniques: Record<string, string | null> };
  deterministic_summary: Record<string, number>; summary: Record<string, number>; comparison_notice: string;
  metrics?: { passed: number; failed: number; unverified: number; total: number; pass_rate: number | null };
  results: Array<{ scenario_id: string; title: string; deterministic_status: string; status: string;
    checks: Array<{ name: string; status: string; detail: string }>;
    content_review: { status: string; reason: string; issues: string[] }; human_review: string;
    turns: Array<{ prompt: string; status: string; answer: string; quality?: string; events: RunEvent[]; evidence?: Evidence[] | null;
      retrieval_evidence?: Array<{ id: string; source_id: string; source_version: string; collection: string; quote: string; title: string }> | null }> }>;
}
export type RunSelection = Pick<ChatTurn, 'id' | 'status'>;
