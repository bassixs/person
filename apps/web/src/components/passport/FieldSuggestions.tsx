import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { ApiError, api, get, pendingOperationIntent, postOperationIntent } from "../../api/client";
import type { Passport, Proposal } from "../../api/types";
import { Spinner } from "../ui";
import { operationError } from "../OperationStatus";
import { useAuth } from "../../lib/auth";

export interface FieldAssistance {
  personaId: string;
  versionId: string;
  revision: number;
  passport: Passport;
  dirty: boolean;
  configured: boolean;
  busy: boolean;
  onApply: (proposalId: string) => Promise<void>;
}

interface SuggestionsOut {
  proposals: Proposal[];
  message: string;
  context_hash: string;
}

type SuggestionInput = { version_id: string; expected_revision: number; field_path: string; passport: Passport };
type SuggestionRequest = { input: SuggestionInput; generate: boolean };
const generation = { generate: true };
const isPaymentUncertain = (error: unknown) => error instanceof ApiError && ["payment_outcome_unknown", "payment_confirmation_required"].includes(error.code);

async function readSavedSuggestions(endpoint: string, input: SuggestionInput) {
  interface Schema { paths?: Record<string, { post?: { parameters?: { name: string; in: string; schema?: { default?: unknown } }[] } }> }
  const schema = await get<Schema>("/openapi.json");
  const parameters = schema?.paths?.["/api/v1/personas/{persona_id}/field-suggestions"]?.post?.parameters;
  // Старый API игнорирует generate и может вызвать модель. Читаем только при известном контракте.
  if (!parameters?.some((p) => p.in === "query" && p.name === "generate" && p.schema?.default === false)) {
    throw new ApiError(400, "suggestions_read_unavailable", "Чтение готовых подсказок недоступно на этой версии сервера.");
  }
  return api<SuggestionsOut>("POST", endpoint, { query: { generate: false }, body: input });
}

export function FieldSuggestions({ assistance: a, path, label, schemaLabels }: {
  assistance: FieldAssistance;
  path: string;
  label: string;
  schemaLabels: Record<string, string>;
}) {
  const qc = useQueryClient();
  const { me } = useAuth();
  const [reportedPaymentUncertain, setPaymentUncertain] = useState(false);
  const [applyError, setApplyError] = useState<string | null>(null);
  const endpoint = `/personas/${a.personaId}/field-suggestions`;
  const actor = me?.id ?? "";
  const current: SuggestionInput = { version_id: a.versionId, expected_revision: a.revision, field_path: path, passport: a.passport };
  const key = (input: SuggestionInput) => ["field-suggestions", actor, endpoint, input];
  const saved = useQuery<SuggestionsOut>({ queryKey: key(current), enabled: false });
  const request = useMutation({
    mutationFn: ({ input, generate }: SuggestionRequest) => generate
      ? postOperationIntent<SuggestionsOut>(actor, endpoint, { query: generation, body: input, scope: path })
      : readSavedSuggestions(endpoint, input),
    retry: false,
    onError: (error, { generate }) => {
      if (generate && isPaymentUncertain(error)) setPaymentUncertain(true);
    },
    onSuccess: (result, { input, generate }) => {
      qc.setQueryData(key(input), result);
      if (generate && result.proposals.length) {
        void qc.invalidateQueries({ queryKey: ["proposals", a.personaId] });
        void qc.invalidateQueries({ queryKey: ["persona", a.personaId] });
      }
    },
  });
  const pendingIntent = actor ? pendingOperationIntent<SuggestionInput>(actor, endpoint, path, generation) : null;
  const pending = pendingIntent?.body;
  const paymentUncertain = reportedPaymentUncertain || pendingIntent?.paymentUncertain;
  const matches = request.variables && JSON.stringify(request.variables.input) === JSON.stringify(current);
  const error = matches ? request.error : null;
  const data = saved.data;
  const disabled = a.busy || request.isPending;
  const send = (generate: boolean, input = current) => {
    setApplyError(null);
    request.mutate({ input, generate });
  };

  const apply = async (id: string) => {
    setApplyError(null);
    try { await a.onApply(id); }
    catch (e) { setApplyError(e instanceof Error ? e.message : "Не удалось выбрать вариант"); }
  };

  return (
    <section className="mt-4 space-y-3 rounded-lg border border-line-strong bg-surface p-4" aria-label={`Варианты ИИ: ${label}`}>
      <p className="text-sm font-semibold text-fg">Варианты по легенде и паспорту</p>
      {!a.configured && <p className="text-sm text-muted">ИИ не подключён. Поле можно заполнить вручную.</p>}
      <div className="flex flex-wrap gap-2">
        <button type="button" className="btn-secondary btn-sm" disabled={disabled} onClick={() => send(false)}>Показать готовые</button>
        {a.configured && !paymentUncertain && !pending && !data?.proposals.length && <button type="button" className="btn-secondary btn-sm" disabled={disabled} onClick={() => send(true)}>Предложить варианты</button>}
        {pending && !paymentUncertain && <button type="button" className="btn-secondary btn-sm" disabled={disabled} onClick={() => send(true, pending)}>Повторить отправку</button>}
      </div>
      {a.configured && !data?.proposals.length && !paymentUncertain && <p className="text-xs text-muted">Создание новых вариантов может быть платным.</p>}
      {request.isPending && <Spinner label={request.variables.generate ? "ИИ сверяет легенду и заполненные поля…" : "Ищем готовые варианты…"} />}
      {(error || paymentUncertain) && <p role="alert" className="text-sm text-danger">
        {paymentUncertain ? "Исход оплаты неизвестен. Можно проверить готовые варианты. Новый запуск недоступен до сверки." : operationError(error, !!request.variables?.generate)}
      </p>}
      {data && !request.isPending && !data.proposals.length && <p className="text-sm text-muted">{data.message || "Готовых вариантов для этого поля пока нет."}</p>}
      {data?.message && !!data.proposals.length && <p className="text-sm text-muted">{data.message}</p>}
      {a.dirty && !!data?.proposals.length && (
        <p className="text-xs text-muted">Учтены несохранённые правки. При выборе сначала сохранится текущий черновик.</p>
      )}
      {data?.proposals.map((pr) => (
        <article key={pr.id} className="space-y-2 rounded-lg border border-line p-3">
          <p className="whitespace-pre-wrap text-sm font-medium text-fg">
            {Array.isArray(pr.proposed_value) ? pr.proposed_value.join(" · ") : pr.proposed_value}
          </p>
          <p className="text-xs text-warning">Гипотеза ИИ — требует решения редактора</p>
          <p className="text-sm text-fg-soft">{pr.rationale}</p>
          {pr.generator.basis?.map((basis, i) => (
            <p key={i} className="text-xs text-muted">
              {basis.path === "original_legend" ? "Исходная легенда" : schemaLabels[basis.path] ?? basis.path}: «{basis.quote}»
            </p>
          ))}
          <button type="button" className="btn-secondary btn-sm" disabled={a.busy} onClick={() => void apply(pr.id)}>
            {a.busy ? "Сохраняем…" : a.dirty ? "Сохранить черновик и выбрать" : "Выбрать вариант"}
          </button>
        </article>
      ))}
      {applyError && <p className="text-sm text-danger" role="alert">{applyError}</p>}
      <p className="text-xs text-muted">Можно оставить «неизвестно» или вписать свой вариант. Самостоятельно ИИ паспорт не меняет.</p>
    </section>
  );
}
