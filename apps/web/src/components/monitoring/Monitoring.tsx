import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { blocksOperationStart, OperationLabel, OperationReadError, OperationStatus, operationBusy, operationError, pollOperations } from "../OperationStatus";
import clsx from "clsx";
import { AlertTriangle, Check, ExternalLink, Play, Quote, Radar, X } from "lucide-react";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { ApiError, get, post, postOperationIntent, put } from "../../api/client";
import type { MonitorFinding, MonitorOverview, MonitorRun, MonitorSettings, SourceOut, TopicDetail } from "../../api/types";
import { useAuth } from "../../lib/auth";
import { FINDING_KIND_LABEL, FREQUENCY_LABEL, fmtDateTime, RUN_STATUS_LABEL } from "../../lib/format";
import { EmptyState, ErrorState, Field, Spinner } from "../ui";

const SEV_TONE: Record<string, string> = {
  critical: "border-danger/40 text-danger",
  important: "border-warning/40 text-warning",
  normal: "border-line-strong text-muted",
};
const SEV_LABEL: Record<string, string> = { critical: "критично", important: "важно", normal: "обычно" };
const RUN_TONE: Record<string, string> = {
  done: "border-success/40 text-success",
  partial: "border-warning/40 text-warning",
  failed: "border-danger/40 text-danger",
  skipped: "border-line-strong text-muted",
  queued: "border-info/40 text-info",
  running: "border-info/40 text-info",
};

export function RunChip({ status }: { status: string }) {
  return <span className={clsx("chip", RUN_TONE[status])}>{RUN_STATUS_LABEL[status] ?? status}</span>;
}

function FindingCard({ f, showTopic }: { f: MonitorFinding; showTopic?: boolean }) {
  const qc = useQueryClient();
  const { can } = useAuth();
  const [edit, setEdit] = useState<string | null>(null);
  const [note, setNote] = useState("");
  const decide = useMutation({
    mutationFn: (accept: boolean) =>
      post(`/monitoring/findings/${f.id}/${accept ? "accept" : "reject"}`, accept ? { text: edit !== null && edit !== f.text ? edit : undefined, note: note || undefined } : { note: note || undefined }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["monitoring"] });
      qc.invalidateQueries({ queryKey: ["topic", f.topic_id] });
      qc.invalidateQueries({ queryKey: ["topic-version", f.topic_id] });
    },
  });
  const manage = can("monitor.manage") && f.status === "pending";
  return (
    <article className={clsx("panel p-4", f.severity === "critical" && "border-danger/40")}>
      <div className="flex flex-wrap items-center gap-1.5 text-xs">
        <span className={clsx("chip", SEV_TONE[f.severity])}>{SEV_LABEL[f.severity]}</span>
        <span className="chip border-line text-fg-soft">{FINDING_KIND_LABEL[f.kind]}</span>
        <span className="chip border-line text-muted">{f.circuit === "facts" ? "факты" : "вопросы и жалобы"}</span>
        {f.auto_flagged && <span className="chip border-warning/40 text-warning">утверждение помечено «спорно»</span>}
        {showTopic && (
          <Link to={`/context/topics/${f.topic_id}?tab=monitoring`} className="font-medium text-fg hover:text-accent">
            {f.topic_title}
          </Link>
        )}
        <span className="ml-auto font-mono text-muted">{fmtDateTime(f.created_at)}</span>
      </div>
      {edit === null ? <p className="mt-2 text-[15px] leading-snug text-fg">{f.text}</p> : (
        <textarea className="input mt-2 min-h-[60px]" value={edit} onChange={(e) => setEdit(e.target.value)} aria-label="Текст находки" />
      )}
      {f.claim_text && (
        <p className="mt-1 text-xs text-muted">
          Утверждение досье: <span className="text-fg-soft">«{f.claim_text}»</span>
        </p>
      )}
      {f.rationale && <p className="mt-1 text-xs text-muted">{f.rationale}</p>}
      {f.quote && (
        <p className="mt-2 flex items-start gap-1 text-xs text-fg-soft">
          <Quote className="mt-0.5 h-3 w-3 shrink-0 text-muted" />
          <span>
            «{f.quote}»{" "}
            {f.material_url ? (
              <a href={f.material_url} target="_blank" rel="noreferrer noopener" className="inline-flex items-center gap-0.5 text-accent hover:underline">
                {f.material_title} <ExternalLink className="h-3 w-3" />
              </a>
            ) : (
              <span className="text-muted">{f.material_title}</span>
            )}{" "}
            {f.quote_found ? <span className="text-success">цитата найдена</span> : <span className="text-danger">цитата не найдена в материале</span>}
          </span>
        </p>
      )}
      {f.status !== "pending" && (
        <p className="mt-2 text-xs text-muted">
          {f.status === "accepted" ? "Принято в черновик" : f.status === "rejected" ? "Отклонено" : "Устарело"}
          {f.decided_by && ` · ${f.decided_by.display_name}`}
          {f.decision_note && ` — ${f.decision_note}`}
        </p>
      )}
      {manage && (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <input className="input h-8 w-full text-sm sm:max-w-xs sm:flex-1" placeholder="Комментарий (необязательно)" value={note} onChange={(e) => setNote(e.target.value)} aria-label="Комментарий к решению" />
          <button className="btn-primary btn-sm" onClick={() => decide.mutate(true)} disabled={decide.isPending || (edit !== null && edit.trim().length < 3)}>
            <Check className="h-4 w-4" /> {edit !== null ? "Принять с правкой" : "В черновик"}
          </button>
          {edit === null && (
            <button className="btn-ghost btn-sm" onClick={() => setEdit(f.text)} disabled={decide.isPending}>
              Изменить
            </button>
          )}
          <button className="btn-ghost btn-sm" onClick={() => decide.mutate(false)} disabled={decide.isPending}>
            <X className="h-4 w-4" /> Отклонить
          </button>
        </div>
      )}
      {decide.error && <p className="mt-2 text-sm text-danger">{(decide.error as ApiError).message}</p>}
    </article>
  );
}

export function FindingsQueue({ topicId, showTopic }: { topicId?: string; showTopic?: boolean }) {
  const [status, setStatus] = useState<"pending" | "accepted" | "rejected">("pending");
  const q = useQuery({
    queryKey: ["monitoring", "findings", topicId, status],
    queryFn: () => get<MonitorFinding[]>("/monitoring/findings", { topic_id: topicId, status }),
    refetchInterval: 15_000,
  });
  return (
    <div>
      <div className="mb-3 flex items-center justify-between gap-2">
        <h3 className="text-base font-semibold text-fg">Находки</h3>
        <select className="input w-auto" value={status} onChange={(e) => setStatus(e.target.value as typeof status)} aria-label="Статус находок">
          <option value="pending">ждут решения</option>
          <option value="accepted">приняты</option>
          <option value="rejected">отклонены</option>
        </select>
      </div>
      {q.isLoading && <Spinner />}
      {q.isError && <ErrorState error={q.error} onRetry={() => void q.refetch()} />}
      {q.data && q.data.length === 0 && <p className="text-sm text-muted">{status === "pending" ? "Новых находок нет." : "Пусто."}</p>}
      <div className="space-y-3">
        {q.data?.map((f) => (
          <FindingCard key={f.id} f={f} showTopic={showTopic} />
        ))}
      </div>
    </div>
  );
}

const runBusy = (run?: MonitorRun | null) => operationBusy(run, run?.status === "queued" || run?.status === "running");

function monitorResult(run: MonitorRun) {
  return run.status === "partial" || run.status === "skipped" ? RUN_STATUS_LABEL[run.status] : undefined;
}

function RunLog({ run, refresh, readError }: { run: MonitorRun; refresh: () => void; readError?: unknown }) {
  return (
    <div className="space-y-1 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        {!run.operation && <RunChip status={run.status} />}
        <span className="font-mono text-muted">{fmtDateTime(run.created_at)}</span>
        <span className="text-muted">{run.trigger === "manual" ? "вручную" : "по расписанию"}</span>
        <span className="text-fg-soft">
          материалов: {run.items_new} новых, {run.items_duplicate} повторов · находок: {run.findings_new}
        </span>
        {run.model && <span className="text-muted">{run.model}</span>}
        {run.cost_rub != null && run.operation?.state !== "unknown" && <span className="font-mono text-muted">{run.cost_rub.toFixed(2)} ₽</span>}
      </div>
      {run.operation && <OperationStatus operation={run.operation} refresh={refresh} readError={readError} doneLabel={monitorResult(run)} />}
      {!run.operation && run.error && <p className="text-warning">{run.error}</p>}
      <ul className="pl-1">
        {run.log.map((e, i) => (
          <li key={i} className={e.ok ? "text-muted" : "text-danger"}>
            {e.name}: {e.ok ? `ответ ${e.http_status ?? ""}${e.feed ? " (лента)" : ""}, новых ${e.items_new ?? 0}, повторов ${e.items_duplicate ?? 0}` : e.error}
          </li>
        ))}
      </ul>
    </div>
  );
}

function unconfirmedSpend(subtotal: number) {
  return `Подтверждено: ${subtotal.toFixed(2)} ₽ · Есть несверенные расходы`;
}

export function TopicMonitoringPanel({ topic }: { topic: TopicDetail }) {
  const qc = useQueryClient();
  const { can, me } = useAuth();
  const manage = can("monitor.manage");
  const st = useQuery({ queryKey: ["monitoring", "settings", topic.id], queryFn: () => get<MonitorSettings>(`/topics/${topic.id}/monitoring`) });
  const sources = useQuery({ queryKey: ["sources"], queryFn: () => get<SourceOut[]>("/sources") });
  const runs = useQuery({
    queryKey: ["monitoring", "runs", topic.id],
    queryFn: () => get<MonitorRun[]>(`/topics/${topic.id}/monitoring/runs`),
    refetchInterval: (q) => pollOperations(q.state.data?.some(runBusy) ?? false, q.state.error),
  });
  const [changes, setChanges] = useState<Partial<MonitorSettings>>({});
  const form = st.data ? { ...st.data, ...changes } : null;
  const dirty = Object.keys(changes).length > 0;
  useEffect(() => {
    if (runs.data?.some((r) => !runBusy(r))) {
      qc.invalidateQueries({ queryKey: ["monitoring", "findings", topic.id] });
      qc.invalidateQueries({ queryKey: ["monitoring", "settings", topic.id] });
      qc.invalidateQueries({ queryKey: ["monitoring", "overview"] });
      qc.invalidateQueries({ queryKey: ["topic", topic.id] });
      qc.invalidateQueries({ queryKey: ["notifications"] });
    }
  }, [runs.data, qc, topic.id]);
  const save = useMutation({
    mutationFn: (f: Partial<MonitorSettings>) =>
      put<MonitorSettings>(`/topics/${topic.id}/monitoring`, {
        enabled: f.enabled,
        frequency: f.frequency,
        source_ids: f.source_ids,
        keywords: f.keywords,
        web_search: f.web_search,
        max_items_per_run: f.max_items_per_run,
        monthly_budget_rub: f.monthly_budget_rub,
      }),
    onSuccess: (d) => {
      qc.setQueryData(["monitoring", "settings", topic.id], d);
      setChanges({});
      qc.invalidateQueries({ queryKey: ["monitoring", "overview"] });
    },
  });
  const run = useMutation({
    mutationFn: () => postOperationIntent<MonitorRun>(me?.id ?? "", `/topics/${topic.id}/monitoring/run`),
    onSettled: () => qc.invalidateQueries({ queryKey: ["monitoring"] }),
  });
  if (st.isError) return <ErrorState error={st.error} onRetry={() => void st.refetch()} />;
  if (st.isLoading || !form) return <Spinner />;
  const set = <K extends keyof MonitorSettings>(k: K, v: MonitorSettings[K]) => setChanges((c) => ({ ...c, [k]: v }));
  const busy = runs.data?.some(runBusy);
  const err = save.error ? (save.error as ApiError).message : run.error ? operationError(run.error, true) : null;

  return (
    <div className="grid gap-5 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.2fr)]">
      <div className="space-y-4">
        <section className="panel space-y-4 p-5">
          <div className="flex items-center justify-between gap-3">
            <h3 className="text-base font-semibold text-fg">Мониторинг темы</h3>
            <label className="flex items-center gap-2 text-sm text-fg-soft">
              <input type="checkbox" checked={form.enabled} disabled={!manage} onChange={(e) => set("enabled", e.target.checked)} />
              {form.enabled ? "включён" : "выключен"}
            </label>
          </div>
          <p className="text-xs text-muted">
            Только для важных тем. Новости сравниваются с утверждённым досье; изменения попадают в черновик лишь после решения редактора.
          </p>
          {!topic.active_version && <p className="text-sm text-warning">Сначала утвердите тему — сравнивать новости пока не с чем.</p>}
          {!form.llm_configured && <p className="text-sm text-warning">ИИ не подключён: материалы будут собираться, но не сравниваться с досье.</p>}
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="Частота" htmlFor={`monitor-frequency-${topic.id}`}>
              <select id={`monitor-frequency-${topic.id}`} className="input" value={form.frequency} disabled={!manage} onChange={(e) => set("frequency", e.target.value as MonitorSettings["frequency"])}>
                {Object.entries(FREQUENCY_LABEL).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
            </Field>
            <Field label={form.budget_limits_enabled ? "Бюджет в месяц, ₽" : "Лимит расходов отключён"} htmlFor={`monitor-budget-${topic.id}`} hint={form.month_spend_uncertain ? unconfirmedSpend(form.month_spent_rub) : `Потрачено в этом месяце: ${form.month_spent_rub.toFixed(2)} ₽`}>
              {form.budget_limits_enabled && <input id={`monitor-budget-${topic.id}`} type="number" min={0} max={100000} className="input" value={form.monthly_budget_rub} disabled={!manage} onChange={(e) => set("monthly_budget_rub", Number(e.target.value))} />}
            </Field>
          </div>
          <Field label="Источники из реестра" hint="Страницы и RSS-ленты. Закрытый доступ и капчи не обходятся.">
            {sources.isLoading && <Spinner label="Загрузка источников…" />}
            {sources.isError && <ErrorState error={sources.error} onRetry={() => void sources.refetch()} />}
            <div className="max-h-44 space-y-1 overflow-y-auto rounded-ui border border-line p-2">
              {sources.data?.length === 0 && <p className="text-xs text-muted">Реестр пуст — добавьте источник в разделе «Источники».</p>}
              {sources.data?.map((s) => (
                <label key={s.id} className="flex cursor-pointer items-center gap-2 text-sm text-fg-soft">
                  <input
                    type="checkbox"
                    disabled={!manage}
                    checked={form.source_ids.includes(s.id)}
                    onChange={(e) => set("source_ids", e.target.checked ? [...form.source_ids, s.id] : form.source_ids.filter((x) => x !== s.id))}
                  />
                  {s.name}
                  {s.status === "disabled" && <span className="text-xs text-warning">отключён</span>}
                  {s.last_error && <span className="text-xs text-danger">ошибка</span>}
                </label>
              ))}
            </div>
          </Field>
          <Field label="На что обратить внимание" htmlFor={`monitor-keywords-${topic.id}`} hint="Ключевые слова и вопросы для анализа новых материалов.">
            <textarea id={`monitor-keywords-${topic.id}`} className="input" maxLength={1000} value={form.keywords} disabled={!manage} onChange={(e) => set("keywords", e.target.value)} />
          </Field>
          <label className="flex items-center gap-2 text-sm text-fg-soft">
            <input type="checkbox" checked={form.web_search} disabled={!manage} onChange={(e) => set("web_search", e.target.checked)} />
            Дополнительный поиск в интернете
            {form.web_search && form.web_search_state === "unavailable" && <span className="text-xs text-warning">— недоступен: провайдер не подключён</span>}
          </label>
          {err && <p className="text-sm text-danger">{err}</p>}
          {dirty && <p className="text-xs text-muted">Сохраните настройки перед запуском мониторинга.</p>}
          {manage && (
            <div className="flex flex-wrap justify-end gap-2">
              <button className="btn-ghost" onClick={() => run.mutate()} disabled={run.isPending || busy || blocksOperationStart(runs.data?.[0]) || !!runs.error || dirty || !form.source_ids.length || !topic.active_version}>
                <Play className="h-4 w-4" /> {busy ? "Идёт прогон…" : "Запустить сейчас"}
              </button>
              <button className="btn-primary" onClick={() => save.mutate(form)} disabled={save.isPending || !dirty}>
                Сохранить
              </button>
            </div>
          )}
          {form.enabled && form.next_run_at && <p className="text-xs text-muted">Следующий прогон: {fmtDateTime(form.next_run_at)}</p>}
        </section>
        <section className="panel p-5">
          <h3 className="mb-3 text-base font-semibold text-fg">Прогоны</h3>
          {runs.isLoading && <Spinner label="Загрузка прогонов…" />}
          {!runs.data?.some((item) => item.operation) && <OperationReadError error={runs.error} refresh={() => void runs.refetch()} />}
          {runs.data?.length === 0 && <p className="text-sm text-muted">Прогонов ещё не было.</p>}
          <div className="space-y-3 divide-y divide-line">
            {runs.data?.map((r) => (
              <div key={r.id} className="pt-3 first:pt-0">
                <RunLog run={r} refresh={() => void runs.refetch()} readError={runs.error} />
              </div>
            ))}
          </div>
        </section>
      </div>
      <div>
        <FindingsQueue topicId={topic.id} />
      </div>
    </div>
  );
}

export function MonitoringOverviewPage() {
  const ov = useQuery({ queryKey: ["monitoring", "overview"], queryFn: () => get<MonitorOverview>("/monitoring/overview"), refetchInterval: (q) => pollOperations(q.state.data?.topics.some((topic) => runBusy(topic.last_run)) ?? false, q.state.error) });
  if (ov.isError && !ov.data) return <ErrorState error={ov.error} onRetry={() => void ov.refetch()} />;
  if (ov.isLoading) return <Spinner />;
  const o = ov.data;
  if (!o) return null;
  return (
    <div className="space-y-6">
      <OperationReadError error={ov.error} refresh={() => void ov.refetch()} />
      <div className="flex flex-wrap gap-2 text-xs">
        <span className={clsx("chip", o.llm_configured ? "border-success/40 text-success" : "border-warning/40 text-warning")}>
          {o.llm_configured ? "сравнение с досье: ИИ подключён" : "ИИ не подключён — только сбор материалов"}
        </span>
        <span className="chip border-warning/40 text-warning">дополнительный веб-поиск недоступен: провайдер не подключён</span>
      </div>
      {o.topics.length === 0 ? (
        <EmptyState icon={<Radar className="h-8 w-8" />} title="Мониторинг ни для одной темы не включён">
          Мониторинг включается редактором для важной утверждённой темы: карточка темы → вкладка «Мониторинг». Остальные темы не отслеживаются.
        </EmptyState>
      ) : (
        <div className="panel overflow-x-auto" tabIndex={0} role="region" aria-label="Таблица: прокрутите вправо для просмотра остальных столбцов">
          <table className="w-full min-w-[760px] text-left text-sm">
            <thead className="border-b border-line">
              <tr className="label-mono">
                <th className="px-4 py-3 font-normal">Тема</th>
                <th className="px-4 py-3 font-normal">Частота</th>
                <th className="px-4 py-3 font-normal">Последний прогон</th>
                <th className="px-4 py-3 font-normal">Ждут решения</th>
                <th className="px-4 py-3 font-normal">Бюджет</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {o.topics.map((t) => (
                <tr key={t.topic_id}>
                  <td className="px-4 py-2.5">
                    <Link to={`/context/topics/${t.topic_id}?tab=monitoring`} className="font-medium text-fg hover:text-accent">
                      {t.title}
                    </Link>
                  </td>
                  <td className="px-4 py-2.5 text-xs text-muted">{FREQUENCY_LABEL[t.frequency]}</td>
                  <td className="px-4 py-2.5 text-xs">
                    {t.last_run ? (
                      <span className="flex flex-wrap items-center gap-1.5">
                        {t.last_run.operation ? <OperationLabel operation={t.last_run.operation} doneLabel={monitorResult(t.last_run)} /> : <RunChip status={t.last_run.status} />}
                        <span className="font-mono text-muted">{fmtDateTime(t.last_run.created_at)}</span>
                        {t.last_run.sources_failed > 0 && (
                          <span className="inline-flex items-center gap-1 text-danger">
                            <AlertTriangle className="h-3 w-3" /> источников с ошибкой: {t.last_run.sources_failed}
                          </span>
                        )}
                      </span>
                    ) : (
                      <span className="text-muted">ещё не было</span>
                    )}
                  </td>
                  <td className="px-4 py-2.5 font-mono text-xs">{t.pending_findings}</td>
                  <td className="px-4 py-2.5 font-mono text-xs text-muted">
                    {t.month_spend_uncertain
                      ? unconfirmedSpend(t.month_spent_rub)
                      : `${t.month_spent_rub.toFixed(2)} ₽`}
                    {ov.data?.budget_limits_enabled && <><br />Лимит: {t.monthly_budget_rub} ₽</>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <FindingsQueue showTopic />
    </div>
  );
}
