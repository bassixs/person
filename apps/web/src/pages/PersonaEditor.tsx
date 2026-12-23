import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import {
  AlertTriangle,
  ArrowLeft,
  Bot,
  CheckCircle2,
  ChevronDown,
  FlaskConical,
  GitBranchPlus,
  History,
  PanelLeft,
  PanelRight,
  Save,
  Send,
  ShieldCheck,
  Sparkles,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { AccessDenied } from "../components/AccessDenied";
import { canReadPersonas } from "../lib/permissions";
import { useAuth } from "../lib/auth";
import { EditorLoadState, editorDataUnavailable } from "../components/EditorLoadState";
import { blocksOperationStart, OPERATION_LABEL, operationBusy } from "../components/OperationStatus";
import { UnsavedChangesDialog } from "../components/UnsavedChangesDialog";
import { useUnsavedChanges } from "../lib/useUnsavedChanges";
import { ApiError, get, IS_DEMO, post, postOperationIntent, put } from "../api/client";
import type {
  ActivationCheck,
  AuditEvent,
  DecisionOut,
  Passport,
  PassportField,
  PassportSchema,
  PersonaDetail,
  VersionDetail,
} from "../api/types";
import { useAmbient } from "../components/Ambient";
import { FieldEditor } from "../components/passport/FieldEditor";
import { StudioPortrait } from "../components/persona/StudioPortrait";
import { StudioChecks } from "../components/persona/StudioChecks";
import { ProfileTab, type ProfileRun } from "../components/persona/Profile";
import { InterviewTab, ProposalsTab } from "../components/persona/AiWork";
import { LabStatusBlock, LabTab, useLab } from "../components/persona/Lab";
import { IssueCard, FinalCheckBlock, issuesBySection, latest, SignalChip, useStartValidation, useValidations, ValidationCard } from "../components/persona/Validation";
import { Modal, PersonaAvatar, PersonaCover, StatusBadge } from "../components/ui";
import { sectionStats, TRAITS, traitKeys } from "../lib/passport";
import { ACTION_LABEL, fmtDateTime, VERSION_STATE_LABEL } from "../lib/format";

type Tab = "studio" | "profile" | "passport" | "interview" | "proposals" | "tests" | "versions";
const TABS: { key: Tab; label: string }[] = [
  { key: "studio", label: "Цельный профиль" },
  { key: "passport", label: "Расширенный паспорт" },
  { key: "profile", label: "Формирование ИИ" },
  { key: "interview", label: "Интервью" },
  { key: "proposals", label: "Предложения" },
  { key: "tests", label: "Тесты" },
  { key: "versions", label: "Версии и история" },
];

function AiPanel({
  p,
  sectionTitle,
  legend,
  canRun,
  onDeepen,
  deepening,
  deepenError,
  onOpenProposals,
  children,
}: {
  p: PersonaDetail;
  sectionTitle: string;
  legend?: string;
  canRun: boolean;
  onDeepen: () => void;
  deepening: boolean;
  deepenError: string | null;
  onOpenProposals: () => void;
  children?: ReactNode;
}) {
  return (
    <div className="space-y-4">
      <div className="panel p-4">
        <div className="flex items-center gap-2 text-sm font-semibold text-fg">
          <Bot className="h-4 w-4 text-accent" /> ИИ-ассистент
        </div>
        {!p.ai_configured && (
          <div className="mt-3 rounded-ui border border-line-strong px-3 py-2 text-xs text-muted">
            ИИ не подключён: интервью и предложения появятся после настройки LLM-провайдера на сервере.
          </div>
        )}
        {p.pending_proposals > 0 && (
          <button className="mt-3 flex w-full items-center gap-2 rounded-ui border border-accent/40 bg-accent/10 px-3 py-2 text-left text-sm text-fg" onClick={onOpenProposals}>
            <Sparkles className="h-4 w-4 text-accent" />
            <span className="flex-1">Ждут решения: {p.pending_proposals}</span>
            <span className="text-xs text-muted">открыть</span>
          </button>
        )}
        <div className="mt-4 space-y-2">
          <div className="flex items-center gap-2 rounded-ui border border-line-strong bg-elevated/50 px-3 py-2 text-sm text-fg">
            <CheckCircle2 className="h-4 w-4 text-success" /> Редактировать вручную
          </div>
          <button
            className="btn-secondary w-full justify-start"
            disabled={!p.ai_configured || !canRun || deepening}
            onClick={onDeepen}
            title={!p.ai_configured ? "ИИ не подключён" : !canRun ? "Доступно для черновика тем, кто правит паспорт" : `ИИ предложит углубление раздела «${sectionTitle}»`}
          >
            <Sparkles className="h-4 w-4" /> {deepening ? "ИИ готовит предложения…" : "Предложить углубление"}
          </button>
          {deepenError && <p className="text-xs text-danger">{deepenError}</p>}
        </div>
        <p className="mt-3 text-xs leading-relaxed text-muted">
          ИИ никогда не сохраняет изменения напрямую: только предложения «было / станет», которые вы принимаете,
          правите или отклоняете.
        </p>
      </div>
      {children}
      {legend && (
        <div className="panel p-4">
          <div className="label-mono">Исходная легенда · неизменяема</div>
          <p className="mt-2 whitespace-pre-wrap text-sm leading-relaxed text-fg-soft">{legend}</p>
        </div>
      )}
    </div>
  );
}

function ActivationDialog({ persona, version, open, onOpenChange }: { persona: PersonaDetail; version: VersionDetail; open: boolean; onOpenChange: (v: boolean) => void }) {
  const qc = useQueryClient();
  const runs = useValidations(persona.id);
  const fin = latest(runs.data, "final");
  const lab = useLab(persona.id);
  const labLast = lab.data?.runs[0];
  const check = useQuery({
    queryKey: ["activation-check", version.id, version.content_hash, fin?.id, fin?.status, labLast?.id, labLast?.status],
    queryFn: () => get<ActivationCheck>(`/personas/${persona.id}/activation-check`, { version_id: version.id }),
    enabled: open,
  });
  const act = useMutation({
    mutationFn: () => post(`/personas/${persona.id}/activate`, { version_id: version.id }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["persona", persona.id] });
      qc.invalidateQueries({ queryKey: ["personas"] });
      qc.invalidateQueries({ queryKey: ["persona-history", persona.id] });
      onOpenChange(false);
    },
  });
  const rejected = act.submittedAt >= check.dataUpdatedAt && act.error instanceof ApiError && act.error.code === "activation_blocked" && Array.isArray(act.error.details)
    ? act.error.details as ActivationCheck["blockers"]
    : null;
  const blockers = rejected ?? check.data?.blockers ?? [];
  return (
    <Modal open={open} onOpenChange={onOpenChange} title={`Активация версии ${version.label}`} description="Решение принимает сервер: критические проблемы и отсутствие актуальных проверок блокируют активацию." wide>
      <EditorLoadState resource="условия активации" query={check} />
      {check.data && !check.error && (
        <div className="space-y-4">
          <div className="font-mono text-xs text-muted">content_hash {check.data.content_hash.slice(0, 16)}…</div>
          {blockers.length > 0 ? (
            <ul className="space-y-2">
              {blockers.map((b) => (
                <li key={b.code} className="flex gap-2 rounded-ui border border-danger/30 bg-danger/5 px-3 py-2 text-sm text-fg-soft">
                  <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-danger" />
                  {b.message}
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-sm text-success">Блокирующих условий нет.</p>
          )}
          <FinalCheckBlock persona={persona} canRun={IS_DEMO && persona.capabilities.can_edit && version.state === "draft"} />
          <LabStatusBlock persona={persona} />
          <p className="text-xs text-muted">
            После активации версия станет неизменной; следующий цикл правок пойдёт в новый черновик.
          </p>
          {act.error && !rejected?.length && <p className="text-sm text-danger">{(act.error as ApiError).message}</p>}
          <div className="flex justify-end gap-2">
            <button className="btn-ghost" onClick={() => onOpenChange(false)}>
              Закрыть
            </button>
            <button className="btn-primary" disabled={blockers.length > 0 || act.isPending} onClick={() => act.mutate()}>
              Активировать
            </button>
          </div>
        </div>
      )}
    </Modal>
  );
}

export function PersonaEditorPage() {
  const { id = "" } = useParams();
  const { can } = useAuth();
  return canReadPersonas(can) ? <PersonaEditor key={id} id={id} /> : <div className="shell"><AccessDenied /></div>;
}

function PersonaEditor({ id }: { id: string }) {
  useAmbient("low");
  const { can, me } = useAuth();
  const readAll = can("persona.read_all");
  const qc = useQueryClient();
  const [params] = useSearchParams();
  const [pickedRun, setPickedRun] = useState<string>();
  const initialRun = pickedRun ?? params.get("profileRun") ?? undefined;
  const initialFailure = params.get("prepare") === "failed";
  const [refineId, setRefineId] = useState<string>();
  const [tab, switchTab] = useState<Tab>(() => params.get("view") === "passport" || IS_DEMO
    ? "passport" : readAll && (initialRun || initialFailure) ? "profile" : "studio");
  const setTab = (next: Tab) => { setRefineId(undefined); switchTab(next); };
  const refine = IS_DEMO ? undefined : (reportId: string) => {
    setDrawer(null);
    setRefineId(reportId);
    switchTab("profile");
  };
  const [finding, setFinding] = useState<string | null>(null);
  const [section, setSection] = useState("legend");
  const [versionId, setVersionId] = useState<string | null>(null);
  const [pendingVersion, setPendingVersion] = useState<string | null>(null);
  const [edit, setEdit] = useState<{ versionId: string; revision: number; passport: Passport } | null>(null);
  const [conflict, setConflict] = useState<string | null>(null);
  const [conflictLoaded, setConflictLoaded] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [savedAt, setSavedAt] = useState<string | null>(null);
  const [activateOpen, setActivateOpen] = useState(false);
  const [helper, setHelper] = useState(false);
  const [drawer, setDrawer] = useState<"nav" | "ai" | null>(null);
  const [fieldApplying, setFieldApplying] = useState(false);

  const persona = useQuery({ queryKey: ["persona", id], queryFn: () => get<PersonaDetail>(`/personas/${id}`) });
  const schema = useQuery({ queryKey: ["passport-schema"], queryFn: () => get<PassportSchema>("/personas/schema"), staleTime: Infinity });
  const vid = versionId ?? edit?.versionId ?? persona.data?.draft_version?.id ?? persona.data?.active_version?.id ?? persona.data?.versions.at(-1)?.id;
  const version = useQuery({
    queryKey: ["persona-version", vid],
    queryFn: () => get<VersionDetail>(`/personas/${id}/versions/${vid}`),
    enabled: !!vid,
  });
  const history = useQuery({
    queryKey: ["persona-history", id],
    queryFn: () => get<AuditEvent[]>(`/personas/${id}/history`),
    enabled: tab === "versions" && readAll,
  });

  const v = editorDataUnavailable(version.error) ? undefined : version.data;
  const p = editorDataUnavailable(persona.error) ? undefined : persona.data;
  const currentEdit = edit?.versionId === vid ? edit : null;
  const dirty = !!currentEdit;
  const local = v ? currentEdit?.passport ?? v.passport : null;
  const readOnly = fieldApplying || p?.status === "archived" || p?.status === "suspended" || !schema.data?.sections.length || editorDataUnavailable(schema.error)
    || !p?.capabilities.can_edit || v?.state !== "draft";

  const save = useMutation({
    mutationFn: () => put<VersionDetail>(`/personas/${id}/versions/${v!.id}`, { passport: local, expected_revision: currentEdit?.revision ?? v!.revision }),
    onMutate: () => currentEdit,
    onSuccess: (data, _variables, submitted) => {
      qc.setQueryData(["persona-version", data.id], data);
      setEdit((current) => {
        if (!current || current.versionId !== data.id) return current;
        if (submitted && JSON.stringify(current.passport) !== JSON.stringify(submitted.passport)) {
          return { ...current, revision: data.revision };
        }
        return null;
      });
      setSaveError(null);
      setSavedAt(data.updated_at);
      qc.invalidateQueries({ queryKey: ["persona", id] });
      qc.invalidateQueries({ queryKey: ["personas"] });
      qc.invalidateQueries({ queryKey: ["persona-history", id] });
    },
    onError: (e: ApiError) => {
      if (e.code === "revision_conflict") { setConflict(e.message); setConflictLoaded(false); }
      else if (e.code === "validation_error" && Array.isArray(e.details))
        setSaveError(`${e.message}: ${(e.details as { message: string }[]).map((d) => d.message).join("; ")}`);
      else setSaveError(e.message);
    },
  });

  const newVersion = useMutation({
    mutationFn: () => post<VersionDetail>(`/personas/${id}/versions`),
    onSuccess: (d) => {
      qc.setQueryData(["persona-version", d.id], d);
      qc.invalidateQueries({ queryKey: ["persona", id] });
      setVersionId(d.id);
    },
  });

  const validations = useValidations(id, readAll, tab !== "studio");
  const submit = useMutation({
    mutationFn: () => post<PersonaDetail>(`/personas/${id}/submit`, { version_id: v!.id }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["persona", id] });
      qc.invalidateQueries({ queryKey: ["personas"] });
    },
  });
  const suspend = useMutation({
    mutationFn: ({ vid, reason }: { vid: string; reason: string }) => post<PersonaDetail>(`/personas/${id}/versions/${vid}/suspend`, { reason }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["persona", id] });
      qc.invalidateQueries({ queryKey: ["personas"] });
      qc.invalidateQueries({ queryKey: ["persona-history", id] });
    },
  });
  const startCheck = useStartValidation(id);
  const deepen = useMutation({
    mutationFn: (sectionKey: string) => postOperationIntent(me?.id ?? "", `/personas/${id}/proposals/deepen`, {
      body: { section: sectionKey }, scope: JSON.stringify([v?.id, v?.revision, sectionKey]),
    }),
    retry: false,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["proposals", id] });
      qc.invalidateQueries({ queryKey: ["persona", id] });
      setHelper(false);
      setTab("proposals");
    },
  });

  const applyFieldSuggestion = async (proposalId: string) => {
    if (!v || !local || readOnly) return;
    setFieldApplying(true);
    try {
      const current = dirty ? await save.mutateAsync() : v;
      await post<DecisionOut>(`/personas/${id}/proposals/${proposalId}/accept`, { expected_revision: current.revision });
      const updated = await get<VersionDetail>(`/personas/${id}/versions/${v.id}`);
      qc.setQueryData(["persona-version", updated.id], updated);
      setEdit(null);
      setSavedAt(updated.updated_at);
      for (const key of [["persona", id], ["proposals", id], ["personas"], ["persona-history", id]]) qc.invalidateQueries({ queryKey: key });
    } catch (e) {
      setSaveError(e instanceof Error ? e.message : "Не удалось выбрать вариант");
      throw e;
    } finally { setFieldApplying(false); }
  };

  const doSave = useCallback(() => {
    if (dirty && !readOnly && !save.isPending) save.mutate();
  }, [dirty, readOnly, save]);

  // Ctrl/Cmd+S — сохранить.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        doSave();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [doSave]);

  const blocker = useUnsavedChanges(dirty);

  const availableProfiles = useQuery({
    queryKey: ["profile-runs", id],
    queryFn: ({signal}) => get<ProfileRun[]>(`/personas/${id}/profile-runs`, {limit:20}, signal),
    enabled: readAll && tab === "studio" && !!v && !readOnly, retry: false,
  });
  const candidate = !availableProfiles.error && availableProfiles.data?.find(item =>
    item.version_id === v?.id && item.base_revision === v?.revision && !item.review &&
    item.status === "done" && item.skill_draft_revision == null && item.result);
  const stats = useMemo(() => (local && schema.data ? sectionStats(local, schema.data) : null), [local, schema.data]);
  const report = dirty || validations.error ? undefined : validations.data?.find(run =>
    run.version_id === v?.id && run.content_hash === v?.content_hash && run.status === "done" && run.is_current
  );
  const secIssues = issuesBySection(report);
  const check = v && latest(validations.data?.filter((run) =>
    run.version_id === v.id && run.content_hash === v.content_hash
  ), "check");
  const operation = check?.operation;
  const checkBusy = operationBusy(check, check?.status === "queued" || check?.status === "running");
  const checkBlocked = blocksOperationStart(check);
  const heldReason = operation?.state === "held"
    ? operation.message || operation.reason_code || "Операция приостановлена до отдельного решения."
    : undefined;
  const checkLabel = operation && (checkBusy || checkBlocked) ? OPERATION_LABEL[operation.state]
    : checkBusy ? "Проверка идёт…" : "Проверить";

  const leaveDialog = (
    <UnsavedChangesDialog
      open={blocker.state === "blocked" || pendingVersion !== null}
      description="Если уйти со страницы, изменения паспорта будут потеряны."
      saving={save.isPending}
      error={save.error ? "Не удалось сохранить изменения. Попробуйте ещё раз." : undefined}
      onStay={() => { blocker.reset?.(); setPendingVersion(null); }}
      onDiscard={() => { setEdit(null); if (pendingVersion) { setVersionId(pendingVersion); setPendingVersion(null); } else blocker.proceed?.(); }}
      onSave={() => save.mutate(undefined, { onSuccess: () => { if (pendingVersion) { setVersionId(pendingVersion); setPendingVersion(null); } else blocker.proceed?.(); } })}
    />
  );
  useEffect(() => {
    if (!finding) return;
    const target = document.getElementById(finding === "portrait" ? "studio-portrait"
      : finding.startsWith("traits.") ? "studio-trait-" + finding.split(".")[1]
      : "passport-field-" + finding) ?? document.getElementById("sec-title");
    target?.scrollIntoView?.({ block: "nearest" });
    if (target instanceof HTMLElement) {
      if (!target.matches("textarea, input, button")) target.tabIndex = -1;
      target.focus();
    }
    setFinding(null);
  }, [finding, tab, section]);
  const sch = editorDataUnavailable(schema.error) ? undefined : schema.data;
  const personaState = <EditorLoadState resource="карточку личности" query={persona} empty={p ? undefined : "Карточка личности недоступна"} />;
  const schemaState = <EditorLoadState resource="схему паспорта" query={schema} empty={sch?.sections.length ? undefined : "Схема паспорта отсутствует"} />;
  if (!p || !sch?.sections.length) {
    return (
      <div className="shell space-y-4">
        <Link to="/personas" className="btn-secondary">К каталогу</Link>
        {personaState}
        {p && schemaState}
        {leaveDialog}
      </div>
    );
  }

  const sec = sch.sections.find((s) => s.key === section) ?? sch.sections[0];
  const legend = p.source_materials.find((m) => m.kind === "original_legend")?.content;

  const updatePassport = (passport: Passport) => {
    if (!v || readOnly) return;
    setEdit({ versionId: v.id, revision: currentEdit?.revision ?? v.revision, passport });
  };
  const openFinding = (path: string) => {
    const key = path.split(".")[0];
    if (key === "portrait" || key === "traits") setTab("studio");
    else if (sch.sections.some((section) => section.key === key)) {
      setSection(key);
      setTab("passport");
    } else {
      setTab("passport");
    }
    setFinding(path);
  };

  const markHypotheses = (paths: string[]) => {
    if (!v || dirty || readOnly || save.isPending || fieldApplying || p.draft_version?.id !== v.id) return;
    const next = structuredClone(v.passport);
    for (const path of paths) {
      const [group, key] = path.split(".");
      const field = next.sections[group]?.fields[key];
      if (!field || !["ai_suggestion", "editor"].includes(field.source_kind) || field.certainty !== "defined") return;
      field.certainty = "hypothesis";
      field.editor_approved = false;
    }
    setDrawer(null);
    updatePassport(next);
  };
  const fieldWarnings = (path: string) => {
    if (!report || !v) return null;
    const issues = report.issues.filter(item => item.severity !== "info" &&
      (item.field_paths.includes(path) || item.fix_field_path === path));
    if (!issues.length) return null;
    const [sectionKey, fieldKey] = path.split(".");
    const field = local?.sections[sectionKey]?.fields[fieldKey];
    return <div className="mb-2 rounded-ui border-l-4 border-warning bg-warning/5 p-2">
      <ul className="space-y-2">{issues.map(issue => <IssueCard key={issue.id} issue={issue} run={report}
        persona={p} sch={sch} version={v} canEdit={!readOnly && !save.isPending} onOpenSection={openFinding} onHypotheses={markHypotheses}
        onOpenProposals={() => setTab("proposals")} />)}</ul>
      {field?.certainty === "defined" && field.source_kind === "ai_suggestion" && !readOnly && !save.isPending &&
        <button className="btn-secondary mt-2" onClick={() => updateField(fieldKey, { ...field, certainty: "hypothesis", editor_approved: false })}>
          Отметить как гипотезу
        </button>}
    </div>;
  };

  const updateField = (fkey: string, f: PassportField) => {
    if (!local || !v) return;
    const passport = {
      ...local,
      sections: { ...local.sections, [sec.key]: { ...local.sections[sec.key], fields: { ...local.sections[sec.key].fields, [fkey]: f } } },
    };
    setEdit({ versionId: v.id, revision: currentEdit?.revision ?? v.revision, passport });
  };
  const updateNarrative = (text: string) => {
    if (!local || !v) return;
    const passport = { ...local, sections: { ...local.sections, [sec.key]: { ...local.sections[sec.key], narrative: text } } };
    setEdit({ versionId: v.id, revision: currentEdit?.revision ?? v.revision, passport });
  };

  const SectionNav = (
    <nav aria-label="Разделы паспорта" className="space-y-1">
      <div className="label-mono mb-2 px-2">Разделы паспорта</div>
      {sch.sections.map((s, i) => {
        const st = stats?.[s.key];
        return (
          <button
            key={s.key}
            onClick={() => {
              const first = report?.issues.filter(issue => issue.severity !== "info")
                .flatMap(issue => [issue.fix_field_path, ...issue.field_paths]).find(path => path?.startsWith(s.key + "."));
              if (first) setFinding(first);
              setSection(s.key);
              setDrawer(null);
            }}
            aria-current={section === s.key ? "true" : undefined}
            className={clsx(
              "flex w-full items-center gap-2.5 rounded-ui px-2.5 py-2 text-left text-sm transition-colors",
              section === s.key ? "bg-elevated text-fg shadow-[inset_2px_0_0_rgb(var(--accent))]" : "text-muted hover:bg-elevated/50 hover:text-fg-soft",
            )}
          >
            <span className="w-4 font-mono text-[11px] text-muted">{i + 1}</span>
            <span className="min-w-0 flex-1 leading-snug">{s.title}
              <span className="mt-1 flex flex-wrap gap-x-2 gap-y-1 text-xs">
                {st && <span className="text-muted">Заполнено {st.filled}/{st.total}</span>}
                {!!st?.hypotheses && <span className="text-muted">Гипотез: {st.hypotheses}</span>}
                {!!secIssues[s.key] && <span className="font-semibold text-warning">Замечаний: {secIssues[s.key]}</span>}
              </span>
            </span>
          </button>
        );
      })}
      <p className="px-2 pt-3 text-[11px] leading-relaxed text-muted">
        Гипотеза сама по себе не означает противоречия.
      </p>
    </nav>
  );

  const versionPicker = (
    <select
      className="input h-7 w-auto py-0 font-mono text-xs"
      value={vid}
      onChange={(e) => {
        if (dirty) { setPendingVersion(e.target.value); return; }
        setEdit(null);
        setConflict(null);
        setSaveError(null);
        setSavedAt(null);
        setVersionId(e.target.value);
      }}
      aria-label="Версия"
      disabled={fieldApplying || save.isPending}
    >
      {p.versions.map((x) => (
        <option key={x.id} value={x.id}>
          v{x.label} · {VERSION_STATE_LABEL[x.state]}
        </option>
      ))}
    </select>
  );
  const studioActions = (runCheck: ReactNode, ready: boolean) => (
    <div className="sticky bottom-2 z-20 flex flex-wrap items-center justify-end gap-1 rounded-ui border border-line bg-surface p-2 shadow-lg sm:gap-2 sm:p-3 [&>button]:max-sm:px-2 [&>button]:max-sm:text-xs">
      <span className="mr-auto text-xs text-muted max-sm:basis-full" role="status">
        {save.isPending ? "Сохранение…" : dirty ? "Есть несохранённые правки" : readOnly ? "Только чтение" :
          ready ? "Проверки пройдены" : (savedAt ? "Сохранено · " : "") + (readAll && p.ai_configured ? "Проверка с ИИ платная" : "Черновик")}
      </span>
      {readAll && <button className="btn-secondary" onClick={() => setHelper(true)}>
        <Sparkles size={16} />Помощник ИИ{p.pending_proposals > 0 && " · " + p.pending_proposals}
      </button>}
      {dirty ? <button className="btn-primary" onClick={doSave} disabled={readOnly || save.isPending}>
        <Save size={16} />Сохранить
      </button> : ready && p.capabilities.can_activate && v?.state === "draft"
        ? <button className="btn-primary" onClick={() => setActivateOpen(true)}>Активировать</button>
        : readOnly && p.capabilities.can_create_version && !p.draft_version
          ? <button className="btn-primary" disabled={newVersion.isPending} onClick={() => newVersion.mutate()}>Новая версия</button>
          : runCheck}
    </div>
  );

  return (
    <div className="shell">
      {tab !== "studio" && (
      <div className="mb-5 flex flex-col gap-4">
        <div className="flex min-w-0 items-center gap-3">
          <Link to="/personas" className="btn-ghost h-9 w-9 shrink-0 px-0" aria-label="К каталогу">
            <ArrowLeft className="h-4 w-4" />
          </Link>
          <PersonaAvatar name={p.display_name} size={56} />
          <div className="min-w-0">
            <h1 className="break-words text-xl font-bold text-fg sm:text-2xl">{p.display_name}</h1>
            <div className="mt-1 flex flex-wrap items-center gap-2">
              <StatusBadge status={p.status} />
              {versionPicker}
              {v && (
                <span className="font-mono text-[11px] text-muted" title="Хэш содержимого: проверки привязываются к нему">
                  #{v.content_hash.slice(0, 8)} · rev {v.revision}
                </span>
              )}
              <SignalChip personaId={id} contentHash={v?.state === "draft" ? v.content_hash : undefined} aiConfigured={p.ai_configured} />
            </div>
          </div>
        </div>
        <div className="passport-actions grid grid-cols-2 items-start gap-2 sm:flex sm:flex-wrap sm:items-center">
          <span className="col-span-full text-xs text-muted empty:hidden" aria-live="polite">
            {save.isPending ? "Сохранение…" : dirty ? "Есть несохранённые правки" : savedAt ? `Сохранено ${fmtDateTime(savedAt)}` : readOnly ? "Только чтение" : ""}
          </span>
          {!readOnly && (
            <button className="btn-primary" onClick={doSave} disabled={!dirty || save.isPending} title="Ctrl+S">
              <Save className="h-4 w-4" /> Сохранить
            </button>
          )}
          {p.capabilities.can_create_version && (
            <button className="btn-secondary hidden sm:inline-flex" onClick={() => newVersion.mutate()} disabled={newVersion.isPending || dirty || save.isPending}>
              <GitBranchPlus className="h-4 w-4" /> Новая версия
            </button>
          )}
          {tab === "passport" && p.capabilities.can_edit && <button
            className="btn-secondary"
            disabled={!p.ai_configured || readOnly || dirty || !validations.isSuccess || startCheck.isPending || checkBusy || checkBlocked}
            aria-describedby={heldReason ? "passport-check-hold-reason" : undefined}
            onClick={() => startCheck.mutate("check")}
            title={!p.ai_configured ? "ИИ не подключён" : dirty ? "Сначала сохраните правки" : "Проверить весь паспорт на противоречия (в фоне)"}
          >
            <ShieldCheck className="h-4 w-4" /> {checkLabel}
          </button>}
          {tab === "passport" && heldReason && (
            <p id="passport-check-hold-reason" className="col-span-full basis-full text-xs text-warning" role="status">
              {!p.capabilities.can_edit && <>{OPERATION_LABEL.held}. </>}
              {heldReason}
            </p>
          )}
          {readAll && <button className="btn-secondary hidden sm:inline-flex" onClick={() => setTab("tests")}>
            <FlaskConical className="h-4 w-4" /> Лаборатория
          </button>}
          {p.capabilities.can_edit && <button
            className="btn-secondary"
            disabled={readOnly || dirty || submit.isPending || p.status === "pending_approval"}
            onClick={() => submit.mutate()}
            title={p.status === "pending_approval" ? "Уже на согласовании" : "Нужна актуальная проверка целостности без critical"}
          >
            <Send className="h-4 w-4" /> {p.status === "pending_approval" ? "На согласовании" : "На согласование"}
          </button>}
          {p.capabilities.can_activate && v?.state === "draft" && (
            <button className="btn-secondary" onClick={() => setActivateOpen(true)} disabled={dirty} title={dirty ? "Сначала сохраните правки" : undefined}>
              <CheckCircle2 className="h-4 w-4" /> Активировать
            </button>
          )}
          {(p.capabilities.can_create_version || readAll) && <details className="col-span-full sm:hidden">
            <summary className="btn-secondary disclosure w-full">Ещё</summary>
            <div className="mt-2 flex flex-wrap gap-2 rounded-ui border border-line bg-surface p-2">
              {p.capabilities.can_create_version && <button className="btn-ghost justify-start" onClick={() => newVersion.mutate()} disabled={newVersion.isPending || dirty || save.isPending}><GitBranchPlus className="h-4 w-4" /> Новая версия</button>}
              {readAll && <button className="btn-ghost justify-start" onClick={() => setTab("tests")}><FlaskConical className="h-4 w-4" /> Лаборатория</button>}
            </div>
          </details>}
        </div>
      </div>

      )}
      {(persona.error || schema.error) && (
        <div className="mb-4 space-y-2">
          {persona.error && personaState}
          {schema.error && schemaState}
        </div>
      )}
      {conflict && (
        <div className="mb-4 flex flex-wrap items-center gap-3 rounded-ui border border-warning/40 bg-warning/10 px-4 py-3 text-sm text-fg-soft" role="alert">
          <AlertTriangle className="h-4 w-4 text-warning" />
          <span className="flex-1">{conflict}</span>
          <button
            className="btn-secondary btn-sm"
            disabled={version.isFetching}
            onClick={async () => {
              const result = await version.refetch();
              if (result.isSuccess && result.data?.id === vid) {
                setConflict("Актуальная версия загружена. Ваши правки сохранены на экране. Скопируйте их перед заменой.");
                setConflictLoaded(true);
              }
            }}
          >
            Загрузить актуальную версию
          </button>
          {currentEdit && <button className="btn-secondary btn-sm" onClick={() => void navigator.clipboard.writeText(JSON.stringify(currentEdit.passport, null, 2))}>Скопировать мои правки</button>}
          {currentEdit && <button className="btn-secondary btn-sm" disabled={!conflictLoaded} onClick={() => { if (window.confirm("Заменить ваши несохранённые правки актуальной версией?")) { setEdit(null); setConflict(null); } }}>Отбросить мои правки</button>}
          {conflictLoaded && v && <details className="basis-full text-sm"><summary className="disclosure font-semibold">Посмотреть актуальную версию</summary>{v.passport.portrait && <p className="mt-2 whitespace-pre-wrap break-words">{v.passport.portrait.text}</p>}{v.passport.traits && <ul className="mt-2">{traitKeys.map((key) => <li key={key}>{TRAITS[key].label}: {v.passport.traits?.[key]?.value ?? "Не определено"}</li>)}</ul>}{sch.sections.map((section) => <div key={section.key} className="mt-3"><h3 className="font-medium">{section.title}</h3>{section.fields.map((field) => { const value = v.passport.sections[section.key]?.fields[field.key]?.value; return <p key={field.key}>{field.label}: {Array.isArray(value) ? value.join(", ") : value || "Не заполнено"}</p>; })}{v.passport.sections[section.key]?.narrative && <p>Описание: {v.passport.sections[section.key].narrative}</p>}</div>)}</details>}
        </div>
      )}
      {submit.error && (
        <div className="mb-4 rounded-ui border border-warning/40 bg-warning/10 px-4 py-3 text-sm text-fg-soft" role="alert">
          {(submit.error as ApiError).message}
        </div>
      )}
      {saveError && (
        <div className="mb-4 rounded-ui border border-danger/40 bg-danger/10 px-4 py-3 text-sm text-fg-soft" role="alert">
          {saveError}
        </div>
      )}
      {p.status === "archived" && (
        <div className="mb-4 rounded-ui border border-line-strong bg-elevated px-4 py-3 text-sm text-muted">Личность в архиве — редактирование недоступно.</div>
      )}

      {tab !== "studio" && (
      <div className="mb-5 local-tabs" role="tablist" aria-label="Разделы личности" onKeyDown={(event) => {
        if (!["ArrowRight", "ArrowLeft", "Home", "End"].includes(event.key)) return;
        const tabs = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]'));
        const current = tabs.indexOf(document.activeElement as HTMLButtonElement);
        const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 : (current + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
        event.preventDefault(); tabs[next]?.focus(); tabs[next]?.click();
      }}>
        {TABS.filter((t) => (readAll || t.key === "passport" || t.key === "studio") && (!IS_DEMO || t.key !== "studio")).map((t) => (
          <button
            key={t.key}
            role="tab"
            id={`persona-tab-${t.key}`}
            aria-controls={`persona-panel-${t.key}`}
            tabIndex={tab === t.key ? 0 : -1}
            aria-selected={tab === t.key}
            onClick={() => setTab(t.key)}
            className={clsx("local-tab", tab === t.key ? "text-fg" : "text-muted hover:text-fg-soft")}
          >
            {t.label}
            {t.key === "proposals" && p.pending_proposals > 0 && (
              <span className="ml-1.5 rounded-full bg-accent px-1.5 py-0.5 text-[10px] font-bold text-white">{p.pending_proposals}</span>
            )}
            {tab === t.key && <span className="local-tab-marker" />}
          </button>
        ))}
      </div>

      )}
      <div role={tab === "studio" ? "region" : "tabpanel"} id={`persona-panel-${tab}`}
        aria-labelledby={tab === "studio" ? "studio-name" : `persona-tab-${tab}`}>
      {tab === "studio" && <div className="mx-auto max-w-6xl">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
          <Link to="/personas" className="btn-ghost"><ArrowLeft size={16} />К каталогу</Link>
          {versionPicker}
        </div>
        <div className="grid items-start gap-5 lg:grid-cols-[30%_minmax(0,1fr)] lg:gap-9">
          <aside className="min-w-0 space-y-3">
            <div className="relative overflow-hidden rounded-2xl">
              <PersonaCover name={p.display_name} className="aspect-[1.7] lg:aspect-[4/5]" />
              <div className="absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/90 to-transparent px-5 pb-5 pt-20">
                <div className="w-fit rounded-full bg-surface"><StatusBadge status={p.status} /></div>
                <h1 id="studio-name" className="mt-2 break-words text-2xl font-bold text-white">{p.display_name}</h1>
              </div>
            </div>
            <div className="flex flex-wrap gap-1">
              {readAll && <button className="btn-ghost" onClick={() => setTab("versions")}><History size={16} />История</button>}
              {readAll && <button className="btn-ghost" onClick={() => setTab("profile")}>Формирование ИИ</button>}
            </div>
            <details className="text-sm">
              <summary className="disclosure cursor-pointer font-semibold">Другие действия</summary>
              <div className="flex flex-wrap gap-2 py-2">
                {readAll && <button className="btn-secondary" onClick={() => setTab("tests")}>Лаборатория</button>}
                {p.capabilities.can_create_version && <button className="btn-secondary" disabled={dirty || save.isPending || newVersion.isPending}
                  onClick={() => newVersion.mutate()}>Новая версия</button>}
                {p.capabilities.can_edit && <button className="btn-secondary" disabled={readOnly || dirty || submit.isPending || p.status === "pending_approval"}
                  onClick={() => submit.mutate()}>На согласование</button>}
                {p.capabilities.can_activate && v?.state === "draft" && <button className="btn-secondary" disabled={dirty} onClick={() => setActivateOpen(true)}>Условия активации</button>}
              </div>
            </details>
          </aside>
          <div className="min-w-0 space-y-4">
            <EditorLoadState resource="версию паспорта" query={version} empty={local ? undefined : "Версия паспорта отсутствует"} />
            {v && local && <>
              {readAll && !readOnly && !dirty && (candidate ? (
                <button className="btn-primary w-full" onClick={() => {setPickedRun(candidate.id); setTab("profile");}}>
                  Посмотреть готовый паспорт
                </button>
              ) : (!local.portrait?.text || local.portrait.text.trim() === legend?.trim()) && legend && (
                <button className="btn-secondary w-full" onClick={() => setTab("profile")}>
                  <Sparkles size={16} />Собрать паспорт из легенды
                </button>
              ))}
              {!!report?.issues.some(i => i.severity !== "info") &&
                <a className="block rounded-ui bg-warning/10 px-4 py-3 text-sm font-semibold text-warning" href="#studio-issues">
                  Замечаний по паспорту · {report.issues.filter(i => i.severity !== "info").length} → К исправлениям
                </a>}
              <StudioPortrait key={"portrait-" + v.id} passport={local} saved={v.passport} legend={legend} readOnly={readOnly} onChange={updatePassport} />
              <button className="btn-secondary w-full justify-between" onClick={() => setTab("passport")}>
                Расширенный паспорт <span className="text-sm text-muted">Разделов · {sch.sections.length}</span>
              </button>
              {readAll ? <StudioChecks key={v.id} persona={p} onProposals={() => setTab("proposals")} personaId={id} version={v} schema={sch}
                validations={validations.error ? undefined : validations.data} dirty={dirty}
                allowStart={!readOnly && p.ai_configured && !save.isPending}
                allowReplay={p.capabilities.can_edit && !fieldApplying && !save.isPending}
                actions={studioActions} onRefine={refine} onHypotheses={markHypotheses} onFinding={openFinding} onTests={() => setTab("tests")} /> : studioActions(null, false)}
            </>}
          </div>
        </div>
        {readAll && <Modal open={helper} onOpenChange={open => { if (!deepen.isPending) setHelper(open); }} title="Помощник ИИ"
          description="Просмотр бесплатный. Формирование и запрос новых предложений оплачиваются отдельно.">
          <div className="space-y-3">
            <button className="btn-secondary w-full" disabled={deepen.isPending} onClick={() => { setHelper(false); setTab("profile"); }}>Дополнить или собрать заново</button>
            <button className="btn-secondary w-full" disabled={deepen.isPending} onClick={() => { setHelper(false); setTab("proposals"); }}>Посмотреть предложения · {p.pending_proposals}</button>
            {!readOnly && <div className="space-y-3 border-t border-line pt-4">
              <label className="text-sm" htmlFor="improve-section">Какой раздел проработать?</label>
              <select className="input" id="improve-section" value={sec.key} onChange={e => setSection(e.target.value)} disabled={deepen.isPending}>
                {sch.sections.map(s => <option key={s.key} value={s.key}>{s.title}</option>)}
              </select>
              {dirty && <p className="text-sm text-muted">Сначала сохраните правки.</p>}
              {deepen.error && <p role="alert">{(deepen.error as ApiError).message}</p>}
              <button className="btn-primary w-full" disabled={dirty || save.isPending || deepen.isPending || !p.ai_configured || v?.id !== p.draft_version?.id}
                onClick={() => deepen.mutate(sec.key)}>{deepen.isPending ? "Готовим предложения…" : "Запросить предложения · платно"}</button>
            </div>}
          </div>
        </Modal>}
      </div>}
      {tab === "passport" && (
        <div className="mb-4 flex gap-2 xl:hidden">
          <button className="btn-secondary h-auto min-h-10 min-w-0 flex-1 justify-start py-2 lg:hidden" onClick={() => setDrawer("nav")}>
            <PanelLeft className="h-4 w-4 shrink-0" />
            <span className="whitespace-normal text-left leading-tight">{sec.title}</span><ChevronDown className="ml-auto h-5 w-5 shrink-0" aria-hidden />
          </button>
          {readAll && <button className="btn-secondary shrink-0" onClick={() => setDrawer("ai")} aria-label="ИИ-ассистент">
            <PanelRight className="h-4 w-4" />
            <span className="hidden sm:inline">ИИ-ассистент</span>
            <span className="sm:hidden">ИИ</span>
          </button>}
        </div>
      )}

      {tab === "passport" && (
        <div className={clsx("grid gap-5 lg:grid-cols-[240px_minmax(0,1fr)]", readAll && "xl:grid-cols-[250px_minmax(0,1fr)_320px]")}>
          <aside className="hidden lg:block">
            <div className="sticky" style={{ top: "calc(var(--nav-height) + 20px)" }}>
              {SectionNav}
            </div>
          </aside>

          <section aria-labelledby="sec-title" className="min-w-0 space-y-4">
            <EditorLoadState resource="версию паспорта" query={version} empty={local ? undefined : "Версия паспорта отсутствует"} />
            {local && (
              <>
                <div>
                  <h2 id="sec-title" className="text-lg font-semibold text-fg">
                    {sec.title}
                  </h2>
                  <p className="mt-1 text-sm text-muted">{sec.description}</p>
                </div>
                {sec.fields.map((f) => (
                  <div key={f.key} className="scroll-mt-24" id={"passport-field-" + sec.key + "." + f.key}>
                    {fieldWarnings(sec.key + "." + f.key)}
                    <FieldEditor
                    sectionKey={sec.key}
                    meta={f}
                    schema={sch}
                    provenance={!dirty ? v?.profile_provenance?.[`${sec.key}.${f.key}`] : null}
                    field={local.sections[sec.key].fields[f.key]}
                    onChange={(nf) => updateField(f.key, nf)}
                    readOnly={readOnly}
                    assistance={v && local ? {
                      personaId: id, versionId: v.id, revision: v.revision, passport: local,
                      dirty, configured: p.ai_configured, busy: fieldApplying || save.isPending,
                      onApply: applyFieldSuggestion,
                    } : undefined}
                  /></div>
                ))}
                <div className="rounded-ui border border-line bg-canvas/40 p-4">
                  <label htmlFor="narrative" className="text-sm font-semibold text-fg">
                    Развёрнутое описание раздела
                  </label>
                  <p className="mb-2 mt-0.5 text-xs text-muted">Нарратив дополняет структурированные поля. Не превращайте неизвестное в факт.</p>
                  <div className="scroll-mt-24" id={"passport-field-" + sec.key + ".narrative"}>
                    {fieldWarnings(sec.key + ".narrative")}
                    <textarea
                    id="narrative"
                    className="input min-h-[180px] resize-y leading-relaxed"
                    value={local.sections[sec.key].narrative}
                    onChange={(e) => updateNarrative(e.target.value)}
                    readOnly={readOnly}
                  /></div>
                </div>
              </>
            )}
          </section>

          {readAll && <aside className="hidden xl:block">
            <div className="sticky" style={{ top: "calc(var(--nav-height) + 20px)" }}>
              <AiPanel
                p={p}
                sectionTitle={sec.title}
                legend={legend}
                canRun={p.capabilities.can_edit && v?.state === "draft"}
                onDeepen={() => deepen.mutate(sec.key)}
                deepening={deepen.isPending}
                deepenError={deepen.error ? (deepen.error as ApiError).message : null}
                onOpenProposals={() => setTab("proposals")}
              >
                <ValidationCard onRefine={refine} dirty={dirty} onHypotheses={markHypotheses}
                  version={v}
                  persona={p}
                  sch={sch}
                  canRun={!readOnly && !dirty && !save.isPending}
                  onOpenSection={openFinding}
                  onOpenProposals={() => setTab("proposals")}
                />
              </AiPanel>
            </div>
          </aside>}
        </div>
      )}

      {readAll && tab === "profile" && <ProfileTab persona={p} schema={sch} version={v} dirty={dirty} busy={fieldApplying || save.isPending} setBusy={setFieldApplying}
        studio={IS_DEMO ? undefined : { initialRun, initialFailure, refineId, onRefineStarted: (id) => { setPickedRun(id); setRefineId(undefined); },
          onApplied: setVersionId, onFinding: openFinding }} />}
      {readAll && tab === "interview" && <InterviewTab persona={p} sch={sch} onProposals={() => setTab("proposals")} />}
      {readAll && tab === "proposals" && (
        <>
          <EditorLoadState resource="версию паспорта" query={version} empty={v ? undefined : "Версия паспорта отсутствует"} />
          <ProposalsTab persona={p} sch={sch} version={v} dirty={dirty} />
        </>
      )}
      {readAll && tab === "tests" && <LabTab persona={p} dirty={dirty} allowStart={IS_DEMO} />}
      {readAll && tab === "versions" && (
        <div className="grid gap-5 lg:grid-cols-2">
          <section className="panel p-5">
            <h2 className="mb-3 flex items-center gap-2 font-semibold text-fg">
              <GitBranchPlus className="h-4 w-4 text-muted" /> Версии
            </h2>
            <ul className="divide-y divide-line text-sm">
              {p.versions.map((x) => (
                <li key={x.id} className="flex flex-wrap items-center gap-x-3 gap-y-1 py-2.5">
                  <span className="font-mono font-semibold text-fg">v{x.label}</span>
                  <span className="chip border-line-strong text-xs text-fg-soft">{VERSION_STATE_LABEL[x.state]}</span>
                  <span className="font-mono text-[11px] text-muted">#{x.content_hash.slice(0, 10)}</span>
                  <span className="ml-auto text-xs text-muted">{fmtDateTime(x.updated_at)}</span>
                  {x.state === "active" && p.capabilities.can_suspend && (
                    <button
                      className="btn-ghost btn-sm text-danger"
                      disabled={suspend.isPending}
                      onClick={() => {
                        const reason = window.prompt("Причина экстренной приостановки версии (попадёт в журнал):");
                        if (reason && reason.trim().length >= 3) suspend.mutate({ vid: x.id, reason: reason.trim() });
                      }}
                    >
                      Приостановить
                    </button>
                  )}
                </li>
              ))}
            </ul>
            <p className="mt-3 text-xs text-muted">Активная версия неизменна; правки идут в новый черновик.</p>
            {p.source_materials.length > 0 && (
              <div className="mt-5 border-t border-line pt-4">
                <div className="label-mono mb-2">Исходные материалы</div>
                {p.source_materials.map((m) => (
                  <p key={m.id} className="whitespace-pre-wrap text-sm text-fg-soft">
                    {m.content}
                  </p>
                ))}
              </div>
            )}
          </section>
          <section className="panel p-5">
            <h2 className="mb-3 flex items-center gap-2 font-semibold text-fg">
              <History className="h-4 w-4 text-muted" /> Журнал
            </h2>
            <EditorLoadState resource="журнал паспорта" query={history} empty={history.data?.length ? undefined : "Записей пока нет"} />
            <ul className="divide-y divide-line text-sm">
              {!editorDataUnavailable(history.error) && history.data?.map((e) => (
                <li key={e.id} className="py-2.5">
                  <div className="flex flex-wrap items-baseline gap-x-2">
                    <span className="font-medium text-fg-soft">{e.actor?.display_name ?? "Система"}</span>
                    <span className="text-muted">{ACTION_LABEL[e.action] ?? e.action}</span>
                    {e.entity_version && <span className="font-mono text-xs text-muted">v{e.entity_version}</span>}
                    <span className="ml-auto font-mono text-[11px] text-muted">{fmtDateTime(e.occurred_at)}</span>
                  </div>
                  {Array.isArray(e.details.changed) && (
                    <div className="mt-1 font-mono text-[11px] text-muted">{(e.details.changed as string[]).join(", ")}</div>
                  )}
                </li>
              ))}
            </ul>
          </section>
        </div>
      )}

      </div>
      {/* Drawer для узких экранов */}
      <Modal open={drawer !== null} onOpenChange={(o) => !o && setDrawer(null)} title={drawer === "nav" ? "Разделы паспорта" : "ИИ-ассистент"}>
        {drawer === "nav" ? SectionNav : readAll && <AiPanel
                p={p}
                sectionTitle={sec.title}
                legend={legend}
                canRun={p.capabilities.can_edit && v?.state === "draft"}
                onDeepen={() => deepen.mutate(sec.key)}
                deepening={deepen.isPending}
                deepenError={deepen.error ? (deepen.error as ApiError).message : null}
                onOpenProposals={() => {
                  setDrawer(null);
                  setTab("proposals");
                }}
              >
                <ValidationCard onRefine={refine} dirty={dirty} onHypotheses={markHypotheses}
                  version={v}
                  persona={p}
                  sch={sch}
                  canRun={!readOnly && !dirty && !save.isPending}
                  onOpenSection={(k) => {
                    openFinding(k);
                    setDrawer(null);
                  }}
                  onOpenProposals={() => {
                    setDrawer(null);
                    setTab("proposals");
                  }}
                />
              </AiPanel>}
      </Modal>

      {v && activateOpen && <ActivationDialog persona={p} version={v} open={activateOpen} onOpenChange={setActivateOpen} />}

      {leaveDialog}
    </div>
  );
}
