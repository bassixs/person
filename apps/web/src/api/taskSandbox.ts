import { ApiError, upload } from "./client";
import type { OperationView } from "./types";

export interface TaskInputs {
  title: string;
  comment: string;
  publication: string;
  attachments: File[];
  topicId: string;
  personaIds: string[];
}

interface TopicReference { topic_id: string; version_id: string; content_hash: string; title: string }
interface Source { title: string; url: string | null; quote: string | null; location: string | null; knowledge_item_id: string | null }
export interface Claim { claim_id: string; text: string; effective_status: string; sources: Source[] }
interface Context {
  status: "ready" | "no_topic" | "topic_selection_required" | "insufficient_evidence";
  as_of: string;
  topic: TopicReference | null;
  candidates: TopicReference[];
  confirmed: Claim[];
  hypotheses: Claim[];
  contradictions: Claim[];
  unavailable_claims: Claim[];
  unknown: string[];
  dossier_conflicts: string[];
  knowledge: { item_id: string; title: string; url: string | null; excerpt: string; page: number | null }[];
}
interface AnalysisItem { text: string; reason?: string; refs?: { material: string; quote: string }[] }
interface Analysis {
  version: string;
  model: string;
  card: {
    summary: string; understood: boolean; understood_reason: string;
    known_facts: AnalysisItem[]; unverified_claims: AnalysisItem[]; conflicts: AnalysisItem[];
    open_questions: string[]; gaps: string[];
  };
  sources: { ref: string; material_id: string; title: string }[];
}
interface PassportReference { persona_id: string; version_id: string; label: string; name: string }
interface Perspectives {
  skill: string; version: string; model: string; rules_version: string;
  shared_focuses: string[];
  evidence_refs: { ref: string; kind: string; object_id: string | null }[];
  perspectives: { persona_id: string; attention: { focus: string; analysis?: string | null; quote?: string | null; basis?: string[]; question: string; information_gap: string | null; evidence: string[] }[] }[];
}
interface Output {
  rules_version: string;
  skills: { skill: string; version: string; model: string }[];
  short_understanding: { ref: string; material_id: string; text: string; truncated: boolean }[];
  questions: string[];
  gaps: string[];
  confirmed: { ref: string; evidence: Claim }[];
  variants: { style: "brief" | "detailed"; text: string; confirmed_refs: string[]; generated_by: "ai"; publication_status: "editorial_review_required"; public_author: string | null }[];
  warnings: { code: string; claim_ids: string[] }[];
  review: { ref: string; verdict: "supported" | "conflict" | "uncertain" }[];
}
export interface SandboxTask {
  id: string;
  title: string;
  created_at: string;
  finished_at: string | null;
  materials: { id: string; role: string; title: string; extraction_status: string; extraction_note: string }[];
  operation: OperationView;
  analysis_status: string | null;
  analysis: Analysis | null;
  context: Context | null;
  context_freshness: "current" | "stale" | null;
  passports: PassportReference[];
  perspective_status: string | null;
  perspectives: Perspectives | null;
  output_status: string | null;
  output: Output | null;
  confirmed_cost_rub: string;
  cost_uncertain: boolean;
}

export const pendingTaskKey = (actor: string) => "lichnosti:sandbox-pending:" + actor;

async function digest(bytes: ArrayBuffer | Uint8Array<ArrayBuffer>) {
  const hash = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(hash), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

export async function submitSandbox(actor: string, input: TaskInputs) {
  const form = new FormData();
  const values = {
    title: input.title.trim(), comment: input.comment.trim(), publication: input.publication.trim(),
    topic_id: input.topicId, persona_ids: input.personaIds, prepare_result: "true",
  };
  form.set("title", values.title);
  if (values.comment) form.set("comment", values.comment);
  if (values.publication) form.set("publication", values.publication);
  if (values.topic_id) form.set("topic_id", values.topic_id);
  for (const id of values.persona_ids) form.append("persona_ids", id);
  form.set("prepare_result", values.prepare_result);
  for (const file of input.attachments) form.append("attachments", file);

  const files = await Promise.all(input.attachments.map(async (file) => [file.name, await digest(await file.arrayBuffer())]));
  const fingerprint = await digest(new TextEncoder().encode(JSON.stringify([values, files])));
  const slot = pendingTaskKey(actor);
  let intent: { key: string; fingerprint: string };
  try {
    const raw = sessionStorage.getItem(slot);
    intent = raw ? JSON.parse(raw) as typeof intent : { key: crypto.randomUUID(), fingerprint };
    if (intent.fingerprint !== fingerprint) {
      throw new ApiError(409, "local_intent_unresolved", "Приём предыдущего запроса не подтверждён. Для безопасного повтора восстановите те же тексты, файлы, тему и порядок персон.");
    }
    sessionStorage.setItem(slot, JSON.stringify(intent));
  } catch (error) {
    if (error instanceof ApiError) throw error;
    throw new ApiError(0, "intent_storage_unavailable", "Браузер не смог сохранить ключ испытания. Запрос не отправлен.");
  }

  try {
    const accepted = await upload<{ id: string }>("/tasks", form, { idempotencyKey: intent.key });
    if (!accepted?.id) throw new ApiError(502, "task_response_invalid", "Сервер не подтвердил приём испытания.");
    return accepted;
  } catch (error) {
    if (error instanceof ApiError && (
      [400, 401, 403, 404, 413, 415, 422].includes(error.status)
      || ["queue_paused", "ingestion_busy", "persona_passport_changed", "payment_confirmation_required", "operation_held"].includes(error.code)
    )) sessionStorage.removeItem(slot);
    throw error;
  }
}
