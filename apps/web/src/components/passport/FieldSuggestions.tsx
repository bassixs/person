import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { postOperationIntent } from "../../api/client";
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

export function FieldSuggestions({ assistance: a, path, label, schemaLabels }: {
  assistance: FieldAssistance;
  path: string;
  label: string;
  schemaLabels: Record<string, string>;
}) {
  const qc = useQueryClient();
  const { me } = useAuth();
  const [applyError, setApplyError] = useState<string | null>(null);
  const [intent, setIntent] = useState<{ version_id: string; expected_revision: number; field_path: string; passport: Passport } | null>(null);
  const current = { version_id: a.versionId, expected_revision: a.revision, field_path: path, passport: a.passport };
  const matches = !!intent && JSON.stringify(intent) === JSON.stringify(current);
  const q = useQuery({
    queryKey: ["field-suggestions", a.personaId, intent],
    queryFn: () => postOperationIntent<SuggestionsOut>(me?.id ?? "", `/personas/${a.personaId}/field-suggestions`, {
      query: { generate: true }, body: intent, scope: path,
    }),
    enabled: matches && a.configured && !a.busy,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    retry: false,
    retryOnMount: false,
  });
  const data = matches ? q.data : undefined;
  useEffect(() => {
    if (data?.proposals.length) {
      qc.invalidateQueries({ queryKey: ["proposals", a.personaId] });
      qc.invalidateQueries({ queryKey: ["persona", a.personaId] });
    }
  }, [data, qc, a.personaId]);

  const apply = async (id: string) => {
    setApplyError(null);
    try { await a.onApply(id); }
    catch (e) { setApplyError(e instanceof Error ? e.message : "Не удалось выбрать вариант"); }
  };

  return (
    <section className="mt-4 space-y-3 rounded-lg border border-line-strong bg-surface p-4" aria-label={`Варианты ИИ: ${label}`}>
      <p className="text-sm font-semibold text-fg">Варианты по легенде и паспорту</p>
      {!a.configured && <p className="text-sm text-muted">ИИ не подключён. Поле можно заполнить вручную.</p>}
      {a.configured && !matches && <button type="button" className="btn-secondary btn-sm" disabled={a.busy} onClick={() => setIntent(current)}>Предложить варианты</button>}
      {a.configured && !matches && <p className="text-xs text-muted">Запрос к ИИ может быть платным.</p>}
      {a.configured && matches && q.isPending && <Spinner label="ИИ сверяет легенду и заполненные поля…" />}
      {matches && q.isError && (
        <div role="alert" className="text-sm text-danger">
          {operationError(q.error, true)}
          <button type="button" className="btn-ghost btn-sm ml-2" onClick={() => void q.refetch()}>Повторить</button>
        </div>
      )}
      {data?.message && <p className="text-sm text-muted">{data.message}</p>}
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
