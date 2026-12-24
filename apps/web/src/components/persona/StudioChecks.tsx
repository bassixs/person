import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ShieldCheck } from "lucide-react";
import { useRef, useState, type ReactNode } from "react";
import { ApiError, get, pendingOperationIntent, postOperationIntent } from "../../api/client";
import type { ActivationCheck, LabOverview, LabRun, PersonaDetail, PassportSchema, ValidationRun, VersionDetail } from "../../api/types";
import { useAuth } from "../../lib/auth";
import { studioPathLabel } from "../../lib/passport";
import { EditorLoadState } from "../EditorLoadState";
import { blocksOperationStart, operationBusy, operationError, OperationStatus, pollOperations } from "../OperationStatus";
import { ReportFixes } from "./ReportFixes";
import { IssueCard, isConflict } from "./Validation";
import type { ProfileRun } from "./Profile";

type Request = { version_id: string; expected_revision: number };
type Accepted = { version_id: string; content_hash: string; final_run_id: string; lab_run_id: string };
type Report = ValidationRun | LabRun;
type Severity = "critical" | "warning" | "info";
const STATUS = { queued: "В очереди", running: "Выполняется", done: "Завершено", failed: "Ошибка выполнения" };
const severityLabel = { critical: "Критично", warning: "Внимание", info: "К сведению" };
const priority = { critical: 2, warning: 1, info: 0 };

function busy(run?: Report) {
  return operationBusy(run, run?.status === "queued" || run?.status === "running");
}

function readPair(key: string): Accepted | null {
  try {
    const raw = sessionStorage.getItem(key);
    return raw ? JSON.parse(raw) as Accepted : null;
  } catch { return null; }
}

function reportFor<T extends Report>(reports: T[] | undefined, id: string | undefined, version: VersionDetail) {
  if (id) return reports?.find((report) => report.id === id);
  return reports?.find((report) => report.version_id === version.id && report.content_hash === version.content_hash)
    ?? reports?.find((report) => report.version_id === version.id);
}

export function StudioChecks({ persona, onProposals, personaId, version, schema, validations, dirty, allowStart, allowReplay, onRefine, onHypotheses, onFinding, onTests, actions }: {
  personaId: string; version: VersionDetail; schema: PassportSchema; validations?: ValidationRun[];
  onRefine?: (id: string) => void;
  persona: PersonaDetail; onProposals: () => void;
  actions: (check: ReactNode, ready: boolean) => ReactNode;
  dirty: boolean; allowStart: boolean; allowReplay: boolean; onHypotheses: (paths: string[]) => void; onFinding: (path: string) => void; onTests: () => void;
}) {
  const { me } = useAuth();
  const qc = useQueryClient();
  const actor = me?.id ?? "";
  const root = "/personas/" + personaId;
  const endpoint = root + "/passport-checks";
  const storage = "lichnosti:passport-checks:" + actor + ":" + personaId + ":" + version.id;
  const [accepted, setAccepted] = useState<Accepted | null>(() => readPair(storage));
  const lock = useRef(false);
  const scope = version.id;
  const pending = actor ? pendingOperationIntent<Request>(actor, endpoint, scope) : null;
  const labHistory = useQuery({ queryKey: ["lab", personaId], queryFn: ({ signal }) => get<LabOverview>(root + "/lab", undefined, signal), retry: false });
  const finalHistory = validations?.filter((run) => run.kind === "final");
  const finalId = reportFor(finalHistory, accepted?.final_run_id, version)?.id ?? accepted?.final_run_id;
  const labId = reportFor(labHistory.data?.runs, accepted?.lab_run_id, version)?.id ?? accepted?.lab_run_id;
  const finalQuery = useQuery({
    queryKey: ["studio-final", actor, personaId, finalId],
    queryFn: ({ signal }) => get<ValidationRun>(root + "/validations/" + finalId, undefined, signal),
    enabled: !!finalId, retry: false, refetchInterval: (q) => pollOperations(busy(q.state.data), q.state.error),
  });
  const labQuery = useQuery({
    queryKey: ["studio-lab", actor, personaId, labId],
    queryFn: ({ signal }) => get<LabRun>(root + "/lab/runs/" + labId, undefined, signal),
    enabled: !!labId, retry: false, refetchInterval: (q) => pollOperations(busy(q.state.data), q.state.error),
  });
  const final = finalQuery.error ? undefined : finalQuery.data;
  const lab = labQuery.error ? undefined : labQuery.data;
  const current = (run?: Report) => !!run && run.version_id === version.id && run.content_hash === version.content_hash;
  const activation = useQuery({
    queryKey: ["studio-activation", personaId, version.id, version.content_hash, final?.id, final?.status, final?.operation?.state, lab?.id, lab?.status, lab?.operation?.state],
    queryFn: ({ signal }) => get<ActivationCheck>(root + "/activation-check", { version_id: version.id }, signal),
    enabled: version.state === "draft", retry: false,
  });
  const profiles = useQuery({
    queryKey: ["profile-runs", personaId],
    queryFn: ({ signal }) => get<ProfileRun[]>(root + "/profile-runs", { limit: 20 }, signal), retry: false,
  });
  const profile = profiles.error ? undefined : profiles.data?.find((run) =>
    run.result && (run.review?.applied_version_id === version.id && run.review.applied_revision === version.revision
    || run.version_id === version.id && (run.base_revision === version.revision || run.review?.revision === version.revision)));
  const start = useMutation({
    mutationFn: (body: Request) => postOperationIntent<Accepted>(actor, endpoint, { body, scope }),
    retry: false,
    onSuccess: (pair) => {
      try { sessionStorage.setItem(storage, JSON.stringify(pair)); } catch { /* The run remains visible in this session. */ }
      setAccepted(pair);
      void qc.invalidateQueries({ queryKey: ["validations", personaId] });
      void qc.invalidateQueries({ queryKey: ["lab", personaId] });
      void activation.refetch();
    },
    onSettled: () => { lock.current = false; },
  });
  const waiting = finalQuery.isFetching && !final || labQuery.isFetching && !lab;
  const prevented = current(final) && (busy(final) || blocksOperationStart(final)) || current(lab) && (busy(lab) || blocksOperationStart(lab));
  const disabled = dirty || !actor || !(pending ? allowReplay : allowStart) || start.isPending || !!pending?.paymentUncertain
    || (!pending && (!validations || labHistory.isPending || !!labHistory.error || waiting || prevented || !!finalQuery.error || !!labQuery.error));
  const findings = new Map<string, { text: string; severity: Severity; sources: Set<string>; paths: Set<string>; lab: boolean }>();
  const add = (text: string, severity: Severity, source: string, paths: string[] = [], fromLab = false) => {
    const key = text.trim().toLocaleLowerCase("ru").replace(/\s+/g, " ").replace(/[.!?]+$/, "");
    if (!key) return;
    const existing = findings.get(key);
    if (!existing) findings.set(key, { text, severity, sources: new Set([source]), paths: new Set(paths), lab: fromLab });
    else {
      existing.sources.add(source);
      paths.forEach((path) => existing.paths.add(path));
      existing.lab ||= fromLab;
      if (priority[severity] > priority[existing.severity]) existing.severity = severity;
    }
  };
  if (!dirty) {
    profile?.result?.conflicts?.forEach((issue) => add(issue.text, "warning", "Формирование", issue.paths));
    profile?.result?.questions?.forEach((issue) => add(issue.text, "info", "Формирование", issue.paths));

    if (current(lab) && lab?.status === "done") lab.results.filter((issue) => issue.verdict !== "pass")
      .forEach((issue) => add(issue.explanation || issue.suggestion || issue.prompt, issue.verdict === "critical" ? "critical" : "warning", "Лаборатория", [], true));
  }
  const reportsByDate = [...(validations ?? [])];
  if (final?.status === "done" && !reportsByDate.some(item => item.id === final.id && item.status === "done")) {
    reportsByDate.push(final);
    reportsByDate.sort((a, b) => b.created_at.localeCompare(a.created_at));
  }
  const latestCheck = reportsByDate.find(run => current(run));
  const integrity = !dirty && latestCheck?.status === "done" && latestCheck.is_current && latestCheck;
  const problems = integrity ? integrity.issues.filter(isConflict) : [];
  const decision = activation.data?.content_hash === version.content_hash ? activation.data : undefined;
  const reports = useRef<HTMLDetailsElement>(null);
  const check = (allowStart || (allowReplay && pending)) && <button className="btn-primary" disabled={disabled} onClick={() => {
        if (disabled || lock.current) return;
        lock.current = true;
        if (reports.current) reports.current.open = true;
        start.mutate(pending?.body ?? { version_id: version.id, expected_revision: version.revision });
      }}>
        <ShieldCheck className="h-4 w-4" aria-hidden /> {start.isPending ? "Ставим проверки…" : pending ? "Повторить отправку" : "Проверить паспорт"}
      </button>;
  const ready = decision?.version_id === version.id && !activation.error && !dirty && !prevented && !pending && !start.isPending && !decision.blockers.length;
  return <>
    {integrity && !problems.length && <section className="panel space-y-3 p-4">
      <p className="font-semibold text-success">Противоречий не найдено</p>
      {allowStart && onRefine && integrity.issues.some(i => i.severity !== "info") &&
        <button className="btn-secondary w-full" onClick={() => onRefine(integrity.id)}>Доработать персонажа с ИИ</button>}
    </section>}
    {integrity && problems.length > 0 && <section id="studio-issues" className="panel scroll-mt-24 space-y-3 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-semibold">Что требует внимания · {problems.length}</h2>
        {allowReplay && persona.status !== "suspended" && persona.status !== "archived" && persona.draft_version?.id === version.id &&
          <ReportFixes key={integrity.id} run={integrity} version={version} schema={schema} personaId={personaId}/>}
      </div>
      {allowStart && onRefine && <button className="btn-primary w-full" onClick={() => onRefine(integrity.id)}>
        Доработать персонажа с ИИ
      </button>}
      <p className="text-xs text-muted">{integrity.kind === "final" ? "Финальная проверка" : "Проверка целостности"} · {integrity.model}</p>
      <ul className="space-y-3">{problems.map(issue => <IssueCard key={issue.id} issue={issue} run={integrity}
        persona={persona} sch={schema} version={version} canEdit={allowReplay && persona.status !== "suspended" && persona.status !== "archived"}
        onHypotheses={onHypotheses} onOpenSection={onFinding} onOpenProposals={onProposals} />)}</ul>
    </section>}
    <details ref={reports} className="panel space-y-4 p-4 sm:p-5">
      <summary id="studio-checks" className="disclosure cursor-pointer font-semibold">
        Проверки паспорта · {dirty ? "есть правки" : ready ? "пройдены" : findings.size ? "замечаний: " + findings.size : "отчёты и условия"}
      </summary>
      <p className="text-sm text-muted">Версия {version.label} · ревизия {version.revision}</p>
    {dirty && <p className="text-sm text-warning">Сохраните изменения перед проверкой. Отчёты относятся к сохранённому содержимому.</p>}
    {!!start.error && <p role="alert" className="text-sm text-danger">{start.error instanceof ApiError && start.error.code === "revision_conflict"
      ? "Черновик изменился. Откройте актуальную версию и проверьте её перед новым запуском." : operationError(start.error, true)}</p>}
    {pending?.paymentUncertain && <p className="text-sm text-warning">Исход предыдущего запроса неизвестен. Проверьте состояния отчётов.</p>}
    <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-1 2xl:grid-cols-2">
      <ReportStatus title="Финальная проверка" run={final} current={current(final) && !dirty} query={finalQuery} requested={!!finalId} />
      <ReportStatus title="Лаборатория" run={lab} current={current(lab) && !dirty} query={labQuery} requested={!!labId}>
        {lab && <button className="btn-ghost btn-sm" onClick={onTests}>Открыть отчёты лаборатории</button>}
      </ReportStatus>
    </div>
    {labHistory.error && !labId && <EditorLoadState resource="историю лаборатории" query={labHistory} />}
    {version.state === "draft" && <div className="rounded-ui border border-line p-3 text-sm">
      <h3 className="mb-1 font-semibold">Условия активации</h3>
      <EditorLoadState resource="условия активации" query={activation} />
      {dirty ? <p className="text-muted">Условия обновятся после сохранения.</p>
        : decision && !activation.error && (decision.blockers.length
          ? <ul className="list-disc space-y-1 pl-5 text-fg-soft">{decision.blockers.map((item, index) => <li key={item.code + index}>{item.message}</li>)}</ul>
          : <p className="text-success">Сервер не обнаружил блокирующих условий.</p>)}
    </div>}
    <details className="space-y-2">
      <summary className="disclosure cursor-pointer font-semibold">Вопросы и наблюдения · {findings.size}</summary>
      {findings.size ? <ul className="space-y-2">
        {[...findings.values()].sort((a, b) => priority[b.severity] - priority[a.severity]).map((item) => <li key={item.text} className="rounded-ui border border-line p-3 text-sm">
          <p className={item.severity === "critical" ? "font-semibold text-danger" : item.severity === "warning" ? "font-semibold text-warning" : "text-muted"}>{severityLabel[item.severity]} · {[...item.sources].join(", ")}</p>
          <p className="mt-1 break-words">{item.text}</p>
          {[...item.paths].map((path) => <button className="btn-ghost btn-sm whitespace-normal" key={path} onClick={() => onFinding(path)}>{studioPathLabel(schema, path)}</button>)}
          {item.lab && <button className="btn-ghost btn-sm" onClick={onTests}>К отчётам лаборатории</button>}
        </li>)}
      </ul> : <p className="text-sm text-muted">{dirty ? "Сводка обновится для сохранённой ревизии." : "Дополнительных замечаний в полученных отчётах нет."}</p>}
    </details>
    </details>
    {actions(check, ready && !!decision?.can_activate_by_role)}
  </>;
}

function ReportStatus({ title, run, current, query, requested, children }: {
  title: string; run?: Report; current: boolean; requested: boolean;
  query: { isLoading: boolean; isFetching: boolean; error: unknown; refetch: () => Promise<unknown> };
  children?: ReactNode;
}) {
  return <div className="min-w-0 space-y-2 rounded-ui border border-line bg-canvas/40 p-3">
    <h3 className="text-sm font-semibold">{title}</h3>
    {requested && <EditorLoadState resource="отчёт" query={query} />}
    {!requested && <p className="text-sm text-muted">Отчёт ещё не запускался.</p>}
    {run && <>
      {!current && <p className="text-sm text-warning">Отчёт неактуален для открытого паспорта.</p>}
      {run.operation ? <OperationStatus operation={run.operation} allowRetry={current} refresh={() => void query.refetch()} />
        : <p className="text-sm text-muted">{STATUS[run.status]}</p>}
      {run.status === "done" && <p className="text-sm">{run.critical_count} критических · {run.warning_count} предупреждений{("pass_count" in run) && " · " + run.pass_count + " пройдено"}</p>}
      {"summary" in run && run.summary && <p className="break-words text-sm text-fg-soft">{run.summary}</p>}
      {children}
    </>}
  </div>;
}
