import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useAuth } from "../../lib/auth";
import { blocksOperationStart, OperationReadError, OperationStatus, operationBusy, operationError, pollOperations } from "../OperationStatus";
import clsx from "clsx";
import { AlertTriangle, CircleCheck, Info, Loader2, ShieldCheck, Sparkles } from "lucide-react";
import { ApiError, get, post, postOperationIntent } from "../../api/client";
import type { ConsistencySignal, PassportSchema, PersonaDetail, Proposal, ValidationIssue, ValidationRun, VersionDetail } from "../../api/types";
import { fmtDateTime } from "../../lib/format";
import { ProposalCard } from "./AiWork";
import { studioPathLabel } from "../../lib/passport";
import { Modal } from "../ui";
import { useState } from "react";

/*
 * Проверка целостности паспорта (ТЗ §3) и «светофор» согласованности (E-028).
 * Проверка действует только для своего content_hash; светофор — подсказка, на активацию не влияет.
 */

const busy = (r?: ValidationRun) => operationBusy(r, r?.status === "queued" || r?.status === "running");

export function useValidations(personaId: string, enabled = true, poll = true) {
  return useQuery({
    queryKey: ["validations", personaId],
    enabled,
    queryFn: () => get<ValidationRun[]>(`/personas/${personaId}/validations`),
    refetchInterval: (q) => pollOperations(poll && (q.state.data ?? []).some(busy), q.state.error),
  });
}

/** Последняя проверка данного вида для текущего содержимого черновика. */
export function latest(runs: ValidationRun[] | undefined, kind: "check" | "final" | "any" = "any") {
  return (runs ?? []).find((r) => kind === "any" || r.kind === kind);
}

/** Количество замечаний (без info) по разделам — для левой навигации. */
export function isConflict(issue: ValidationIssue) {
  return issue.severity === "critical" || (issue.kind === "contradiction" && issue.severity === "warning");
}

export function issuesBySection(run?: ValidationRun) {
  const out: Record<string, number> = {};
  if (!run || run.status !== "done" || !run.is_current) return out;
  for (const i of run.issues) {
    if (!isConflict(i)) continue;
    for (const s of new Set([...i.field_paths, i.fix_field_path].filter(Boolean).map((f) => f!.split(".")[0]!))) out[s] = (out[s] ?? 0) + 1;
  }
  return out;
}

export function useStartValidation(personaId: string) {
  const qc = useQueryClient();
  const { me } = useAuth();
  return useMutation({
    mutationFn: (kind: "check" | "final") => {
      const current = qc.getQueryData<ValidationRun[]>(["validations", personaId])?.find((run) => run.kind === kind && run.is_current);
      if (blocksOperationStart(current)) {
        throw new ApiError(409, current?.operation?.state === "held" ? "operation_held" : "payment_confirmation_required", "");
      }
      return postOperationIntent<ValidationRun>(me?.id ?? "", `/personas/${personaId}/validations`, { body: { kind }, scope: kind });
    },
    onSettled: () => qc.invalidateQueries({ queryKey: ["validations", personaId] }),
  });
}

/* ---------------- «Светофор» ---------------- */

const LIGHT = {
  green: { cls: "bg-success", label: "Противоречий не видно" },
  yellow: { cls: "bg-warning", label: "Возможна неуточнённость" },
  red: { cls: "bg-danger", label: "Похоже на противоречие" },
} as const;

export function SignalChip({ personaId, contentHash, aiConfigured }: { personaId: string; contentHash?: string; aiConfigured: boolean }) {
  const q = useQuery({
    queryKey: ["consistency", personaId, contentHash],
    queryFn: () => get<ConsistencySignal>(`/personas/${personaId}/consistency`),
    enabled: !!contentHash && aiConfigured,
    refetchInterval: (s) => pollOperations(operationBusy(s.state.data, s.state.data?.status === "pending"), s.state.error),
  });
  if (!aiConfigured || !contentHash) return null;
  const d = q.data;
  const operation = d?.operation && <OperationStatus operation={d.operation} refresh={() => void q.refetch()} readError={q.error} />;
  if (d?.operation && d.operation.state !== "done") return operation;
  if (q.error && !operation) return <OperationReadError error={q.error} refresh={() => void q.refetch()} />;
  if (!d || d.status === "pending")
    return (
      <span className="chip text-[11px] text-muted" title="Быстрая оценка согласованности считается">
        <Loader2 className="h-3 w-3 animate-spin" /> светофор…
      </span>
    );
  if (d.status === "unavailable" || !d.level || !(d.level in LIGHT)) return operation ?? null;
  const l = LIGHT[d.level as keyof typeof LIGHT];
  return (
    <>
      <span className="chip text-[11px] text-fg-soft"
        title={d.model ? "Быстрая подсказка · " + d.model : "Быстрая подсказка согласованности"}>
        <span className={clsx("h-2 w-2 rounded-full", l.cls)} /> {l.label}
      </span>
      {operation}
    </>
  );
}

/* ---------------- Отчёт ---------------- */

const SEV = {
  critical: { icon: AlertTriangle, cls: "border-danger/40 bg-danger/5", text: "text-danger", label: "Критично" },
  warning: { icon: AlertTriangle, cls: "border-warning/40 bg-warning/5", text: "text-warning", label: "Уточнить" },
  info: { icon: Info, cls: "border-line bg-elevated/40", text: "text-muted", label: "Не проблема" },
} as const;
const KIND = { contradiction: "противоречие", unspecified: "неуточнённость", unusual_compatible: "необычно, но совместимо" } as const;

export function IssueCard({
  issue,
  run,
  persona,
  sch,
  canEdit,
  version,
  onHypotheses,
  onOpenSection,
  onOpenProposals,
}: {
  issue: ValidationIssue;
  run: ValidationRun;
  persona: PersonaDetail;
  sch: PassportSchema;
  canEdit: boolean;
  version?: VersionDetail;
  onHypotheses: (paths: string[]) => void;
  onOpenSection: (key: string) => void;
  onOpenProposals: () => void;
}) {
  const qc = useQueryClient();
  const s = SEV[isConflict(issue) ? issue.severity : "info"];
  const [expanded, setExpanded] = useState(false);
  const [preview, setPreview] = useState(false);
  const matches = !!version && version.id === run.version_id && version?.content_hash === run.content_hash;
  const [selection, setSelection] = useState<{ revision: number; paths: string[] } | null>(null);
  const editable = matches && run.is_current && version?.state === "draft" && canEdit
    && persona.draft_version?.id === version.id && !["archived", "suspended"].includes(persona.status);
  const canFix = editable && !!issue.fix_field_path && issue.fix_value != null;
  const clarify = issue.kind === "unspecified" && issue.severity === "warning" && !issue.fix_field_path;
  const focusPath = clarify && (issue.field_paths.find(path => path === "portrait") ||
    (issue.field_paths.every(path => path.startsWith("traits.")) && issue.field_paths[0]));
  const options = editable && clarify && !focusPath ? [...new Set(issue.field_paths)].flatMap(path => {
    const [section, key] = path.split(".");
    const field = version.passport.sections[section]?.fields[key];
    if (!field || !["ai_suggestion", "editor"].includes(field.source_kind) || field.certainty !== "defined" || !field.value) return [];
    return [{ path, text: Array.isArray(field.value) ? field.value.join(", ") : field.value }];
  }) : [];
  const proposals = useQuery({
    queryKey: ["proposals", persona.id],
    queryFn: () => get<Proposal[]>(`/personas/${persona.id}/proposals`, { status: "all" }),
    enabled: preview && canFix,
  });
  const propose = useMutation({
    mutationFn: () => post<Proposal>(`/personas/${persona.id}/validations/${run.id}/issues/${issue.id}/propose`),
    onSuccess: () => {
      setPreview(true);
      qc.invalidateQueries({ queryKey: ["validations", persona.id] });
      qc.invalidateQueries({ queryKey: ["proposals", persona.id] });
      qc.invalidateQueries({ queryKey: ["persona", persona.id] });
    },
  });
  const proposal = proposals.data?.find(pr => pr.id === (issue.proposal_id ?? propose.data?.id));
  return (
    <li className={clsx("rounded-ui border p-3", s.cls)}>
      <div className="flex items-start gap-2">
        <s.icon className={clsx("mt-0.5 h-4 w-4 shrink-0", s.text)} />
        <div className="min-w-0 flex-1">
          <div className="text-sm font-semibold text-fg">{issue.title}</div>
          <div className={clsx("text-[11px] font-semibold", s.text)}>
            {clarify ? "Наблюдение из прежней проверки" : s.label + " · " + KIND[issue.kind]}
          </div>
        </div>
      </div>
      <details className="mt-1 text-[13px]" onToggle={e => setExpanded(e.currentTarget.open)}>
        <summary className="disclosure cursor-pointer">Почему это важно</summary>
        <p className="break-words leading-relaxed text-fg-soft">{issue.explanation}</p>
      </details>
      {focusPath && !expanded && <button className="btn-secondary btn-sm mt-2" onClick={() => onOpenSection(focusPath)}>
        {focusPath === "portrait" ? "Открыть описание" : "Перейти к шкалам характера"}
      </button>}
      {options.length > 0 && version && <>
        <p className="mt-2 text-sm">Если это догадки, отметьте их как гипотезы. Если ошибочен сам текст, откройте поле ниже.</p>
        <button className="btn-secondary btn-sm mt-2" onClick={() => setSelection({ revision: version.revision, paths: [] })}>
          Выбрать гипотезы
        </button>
        <Modal open={!!selection} onOpenChange={open => { if (!open) setSelection(null); }}
          title="Что считать предположением?" description="Выберите только те поля, где сведения не подтверждены. Если предположение занимает часть поля, отредактируйте его отдельно.">
          {options.map(({path, text}) => <label key={path} className="flex items-start gap-3 border-b border-line py-3">
            <input type="checkbox" className="mt-1 accent-accent" checked={selection?.paths.includes(path) ?? false}
              onChange={e => {
                if (!selection) return;
                setSelection({ ...selection, paths: e.target.checked ? [...selection.paths, path] : selection.paths.filter(p => p !== path) });
              }} />
            <span className="min-w-0 break-words text-sm"><b>{studioPathLabel(sch, path)}</b>
              <span className="mt-1 block whitespace-pre-wrap">{text}</span>
            </span>
          </label>)}
          <p className="my-3 text-xs text-muted">Статус изменится с «Определено» на «Гипотеза». Отметка редактора снимется. Сохраните изменения в паспорте. Это бесплатно.</p>
          {selection && version.revision !== selection.revision && <p role="alert">Паспорт изменился. Откройте замечание заново.</p>}
          <button className="btn-primary" disabled={!selection?.paths.length || version.revision !== selection.revision}
            onClick={() => { if (selection) { onHypotheses(selection.paths); setSelection(null); } }}>
            Отметить как гипотезы · {selection?.paths.length}
          </button>
        </Modal>
      </>}
      {(expanded || (!options.length && !focusPath)) && issue.suggestion && <p className={clsx("mt-1.5 break-words text-[13px] text-muted", !expanded && "line-clamp-2")} title={issue.suggestion}>{issue.suggestion}</p>}
      {(expanded || !focusPath) && <div className="mt-2 flex flex-wrap gap-1.5">
        {(expanded ? issue.field_paths : issue.field_paths.slice(0, 2)).map((fp) => (
          <button key={fp} className="chip max-w-full whitespace-normal break-words text-left text-xs text-fg-soft hover:border-fg/40" onClick={() => onOpenSection(fp)}>
            {studioPathLabel(sch, fp)}
          </button>
        ))}
        {!expanded && issue.field_paths.length > 2 && <button className="btn-ghost btn-sm" onClick={e => {
          const details = e.currentTarget.closest("li")?.querySelector("details");
          if (details) details.open = true;
        }}>Ещё {issue.field_paths.length - 2}</button>}
      </div>}
      {canFix && version && (
        <div className="mt-3">
          <button className="btn-secondary btn-sm" disabled={propose.isPending}
            onClick={() => issue.proposal_id || propose.data ? setPreview(true) : propose.mutate()}>
            <Sparkles size={14} />{propose.isPending ? "Открываем…" : "Показать исправление"}
          </button>
          {propose.error && <p role="alert" className="mt-1 text-xs text-danger">{(propose.error as ApiError).message}</p>}
          <Modal open={preview} onOpenChange={setPreview} title="Исправление из отчёта" wide
            description="Без нового запроса к ИИ. После применения потребуется заново проверить паспорт.">
            {proposals.isFetching ? <p>Получаем предложение…</p> :
              !proposals.error && proposal && proposal.version_id === version.id && proposal.origin === "validation"
                ? <ProposalCard key={proposal.id} pr={proposal} sch={sch} persona={persona} version={version}
                    canDecide={canEdit} blockedReason={proposal.base_content_hash !== version.content_hash ? "Паспорт изменился после проверки." : null} />
                : <button className="btn-secondary" onClick={onOpenProposals}>Открыть предложения</button>}
          </Modal>
        </div>
      )}
      {!focusPath && !options.length && !issue.fix_field_path && issue.severity !== "info" &&
        <p className="mt-2 text-xs text-muted">Готовой замены нет. Нажмите на название поля, чтобы проверить его вручную.</p>}
    </li>
  );
}

export function ValidationCard({
  persona,
  sch,
  canRun,
  onRefine,
  dirty,
  version,
  onHypotheses,
  onOpenSection,
  onOpenProposals,
}: {
  persona: PersonaDetail;
  sch: PassportSchema;
  canRun: boolean;
  onRefine?: (id: string) => void;
  dirty: boolean;
  version?: VersionDetail;
  onHypotheses: (paths: string[]) => void;
  onOpenSection: (key: string) => void;
  onOpenProposals: () => void;
}) {
  const runs = useValidations(persona.id);
  const start = useStartValidation(persona.id);
  const run = latest(runs.data?.filter(item => item.version_id === version?.id));
  const running = busy(run);
  const check = runs.data?.find((item) => item.is_current && item.kind === "check");
  const blocked = blocksOperationStart(check);
  const outdated = dirty || !run?.is_current || version?.content_hash !== run.content_hash;
  const problems = run?.issues.filter(isConflict) ?? [];
  const infos = run?.issues.filter(i => !isConflict(i)) ?? [];

  return (
    <div className="panel p-4">
      <div className="flex items-center gap-2 text-sm font-semibold text-fg">
        <ShieldCheck className="h-4 w-4 text-accent" /> Проверка целостности
      </div>
      {run?.status === "done" && run.operation?.state === "done" && !outdated &&
        <span className="chip mt-2 text-success">Завершено</span>}
      {run?.operation && (run.status !== "done" || run.operation.state !== "done")
        ? <OperationStatus operation={run.operation} refresh={() => void runs.refetch()} readError={runs.error} />
        : <OperationReadError error={runs.error} refresh={() => void runs.refetch()} />}
      {blocked && check?.id !== run?.id && check?.operation && (
        <OperationStatus operation={check.operation} refresh={() => void runs.refetch()} readError={runs.error} />
      )}
      {run?.operation && (run.started_by || run.model) && (
        <p className="mt-2 text-xs text-muted">{[run.started_by?.display_name, run.model].filter(Boolean).join(" · ")}</p>
      )}
      {runs.isSuccess && !run && <p className="mt-2 text-xs text-muted">Проверка ещё не запускалась. ИИ проверит весь паспорт на противоречия между разделами.</p>}
      {running && !run?.operation && (
        <p className="mt-3 flex items-center gap-2 text-sm text-fg-soft">
          <Loader2 className="h-4 w-4 animate-spin text-accent" /> {run?.kind === "final" ? "Финальная проверка" : "Проверка"} идёт…
        </p>
      )}
      {!run?.operation && run?.status === "failed" && <p className="mt-3 text-sm text-danger">Проверка не удалась: {run.error}</p>}
      {run?.status === "done" && outdated && <p className="mt-3 text-sm text-muted">
        {dirty ? "Есть несохранённые правки. Сохраните паспорт, чтобы обновить проверку." : "Отчёт относится к прежнему тексту. Для новых замечаний запустите проверку снова."}
      </p>}
      {run?.status === "done" && !outdated && (
        <div className="mt-3 space-y-3">
          <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
            <span className="chip text-muted">Проверен текущий текст</span>
            <span className="chip text-muted">{run.kind === "final" ? "финальная" : "обычная"}</span>
            {run.finished_at && <span className="text-muted">{fmtDateTime(run.finished_at)}</span>}
          </div>
          {problems.length > 0 && !problems.some(i => i.severity === "critical") && <p className="text-sm text-fg-soft">
            Критических противоречий нет. Предупреждений — {problems.length}. Они сами по себе не мешают активации.
          </p>}
          {run.issues.some(i => i.severity !== "info") && canRun && onRefine && persona.ai_configured && !runs.error &&
            <button className="btn-primary w-full whitespace-normal" onClick={() => onRefine(run.id)}>
              <Sparkles size={16}/> Доработать персонажа с ИИ
            </button>}
          {run.summary && <details><summary className="disclosure cursor-pointer text-sm">Вывод ИИ</summary><p className="mt-2 text-[13px] text-fg-soft">{run.summary}</p></details>}
          {problems.length === 0 ? (
            <p className="flex items-center gap-2 text-sm text-success">
              <CircleCheck className="h-4 w-4" /> Противоречий не найдено
            </p>
          ) : (
            <ul className="space-y-2">
              {problems.map((i) => (
                <IssueCard key={i.id} issue={i} version={version} run={run} persona={persona} sch={sch} canEdit={canRun && !runs.error} onHypotheses={onHypotheses} onOpenSection={onOpenSection} onOpenProposals={onOpenProposals} />
              ))}
            </ul>
          )}
          {infos.length > 0 && (
            <details className="text-sm">
              <summary className="disclosure text-xs text-muted">Наблюдения без противоречий · {infos.length}</summary>
              <ul className="mt-2 space-y-2">
                {infos.map((i) => (
                  <IssueCard key={i.id} issue={i} version={version} run={run} persona={persona} sch={sch} canEdit={canRun && !runs.error && i.kind === "unspecified" && !i.fix_field_path} onHypotheses={onHypotheses} onOpenSection={onOpenSection} onOpenProposals={onOpenProposals} />
                ))}
              </ul>
            </details>
          )}
        </div>
      )}
      {canRun && persona.ai_configured && (
        <button className="btn-secondary mt-3 w-full justify-start" disabled={running || blocked || start.isPending || !!runs.error} onClick={() => start.mutate("check")}>
          <ShieldCheck className="h-4 w-4" /> {running ? "Проверка идёт…" : run ? "Проверить снова · платно" : "Проверить целостность"}
        </button>
      )}
      {start.error && <p className="mt-2 text-xs text-danger">{operationError(start.error, true)}</p>}
    </div>
  );
}

/** Блок финальной проверки в диалоге активации. */
export function FinalCheckBlock({ persona, canRun }: { persona: PersonaDetail; canRun: boolean }) {
  const runs = useValidations(persona.id);
  const start = useStartValidation(persona.id);
  const final = (runs.data ?? []).find((r) => r.kind === "final" && r.version_id === persona.draft_version?.id);
  const running = busy(final);
  const current = final?.status === "done" && final.is_current;
  return (
    <div className="rounded-ui border border-line p-3">
      <div className="text-sm font-semibold text-fg">Финальная проверка целостности</div>
      <p className="mt-1 text-xs text-muted">
        Самая тщательная модель проверяет весь паспорт. Нужна для активации и действует только для текущего содержимого.
      </p>
      {final?.operation
        ? <OperationStatus operation={final.operation} refresh={() => void runs.refetch()} readError={runs.error} />
        : <OperationReadError error={runs.error} refresh={() => void runs.refetch()} />}
      {running && !final?.operation && (
        <p className="mt-2 flex items-center gap-2 text-sm text-fg-soft">
          <Loader2 className="h-4 w-4 animate-spin text-accent" /> Идёт…
        </p>
      )}
      {current && (
        <p className={clsx("mt-2 text-sm", final.critical_count ? "text-danger" : "text-muted")}>
          {final.critical_count ? `Критических противоречий: ${final.critical_count}` : "В отчёте нет критических противоречий"}
          {final.issues.some(i => isConflict(i) && i.severity === "warning") && <span className="text-muted"> · уточнить: {final.issues.filter(i => isConflict(i) && i.severity === "warning").length}</span>}
        </p>
      )}
      {!final?.operation && final?.status === "failed" && <p className="mt-2 text-sm text-danger">Не удалась: {final.error}</p>}
      {canRun && persona.ai_configured && !running && !blocksOperationStart(final) && (
        <button className="btn-secondary btn-sm mt-2" onClick={() => start.mutate("final")} disabled={start.isPending || !!runs.error}>
          <ShieldCheck className="h-3.5 w-3.5" /> {current ? "Повторить финальную проверку" : "Запустить финальную проверку"}
        </button>
      )}
      {!persona.ai_configured && <p className="mt-2 text-xs text-muted">ИИ не подключён — финальная проверка недоступна.</p>}
      {start.error && <p className="mt-2 text-xs text-danger">{operationError(start.error, true)}</p>}
    </div>
  );
}
