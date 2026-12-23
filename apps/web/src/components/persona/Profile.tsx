import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { ApiError, get, pendingOperationIntent, post, postOperationIntent } from "../../api/client";
import type { OperationView, PassportSchema, PersonaDetail, VersionDetail } from "../../api/types";
import { useAuth } from "../../lib/auth";
import { fmtDateTime } from "../../lib/format";
import { EditorLoadState } from "../EditorLoadState";
import { OperationLabel, OperationStatus, blocksOperationStart, operationBusy, operationError, pollOperations } from "../OperationStatus";
import { fieldMeta } from "./AiWork";
import { Modal } from "../ui";
import { studioPathLabel } from "../../lib/passport";
import { hasStudioSelection, StudioPreview, type ProfileMode, type ProfileReviewResult, type StudioResult } from "./StudioPreview";

type Finding = { paths: string[]; text: string };
type Review = ProfileReviewResult;
export type ProfileRun = {
  mode?: ProfileMode | null;
  id: string; version_id: string; base_revision: number; sections: string[]; protected_paths: string[];
  skill_draft_revision: number | null; status: string; operation: OperationView | null; created_at: string;
  confirmed_cost_rub?: string; cost_uncertain?: boolean;
  review: Review | null; result: StudioResult | null;
};
export type StartBody = { version_id: string; expected_revision: number; sections?: string[]; mode?: ProfileMode; validation_id?: string };
const skipReason: Record<string, string> = { manual: "сохранена ручная правка", changed: "значение изменилось после запуска", source: "сохранено исходное сведение", unknown: "данных нет", unverified_source: "источник не подтвердил предложение" };
const valueText = (value: string | string[] | null | undefined) => Array.isArray(value) ? value.join(", ") : value || "Не заполнено";
function explain(error: unknown) {
  if (error instanceof ApiError) {
    if (error.code === "revision_conflict") return "Паспорт изменился. Обновите его и снова просмотрите предложения.";
    if (error.code === "original_legend_required") return "Для подготовки профиля нужно сохранённое исходное описание.";
    if (error.code === "profile_already_applied") return "Решение по этому результату уже сохранено. Обновите результат.";
    if (error.code === "profile_not_applicable") return "Этот результат пока нельзя применить.";
    if (error.code === "llm_not_configured") return "Подготовка профиля сейчас недоступна. Обратитесь к администратору.";
    if (error.code === "profile_sections_invalid") return "Не удалось выбрать разделы. Обновите результат и попробуйте снова.";
  }
  return operationError(error, true);
}

interface StudioActions {
  initialRun?: string;
  refineId?: string;
  onRefineStarted?: (id: string) => void;
  initialFailure?: boolean;
  onApplied: (versionId: string) => void;
  onFinding: (path: string) => void;
}

export function ProfileTab({ persona, schema, version, dirty, busy, setBusy, studio }: {
  persona: PersonaDetail; schema: PassportSchema; version?: VersionDetail; dirty: boolean; busy: boolean; setBusy: (value: boolean) => void; studio?: StudioActions;
}) {
  const { me } = useAuth();
  const qc = useQueryClient();
  const path = `/personas/${persona.id}/profile-runs`;
  const [selectedId, setSelectedId] = useState<string | null>(studio?.initialRun ?? null);
  const [paths, setPaths] = useState<string[] | null>(null);
  const [confirmRebuild, setConfirmRebuild] = useState(false);
  const applyLock = useRef(false);
  const startLock = useRef(false);
  const [sections, setSections] = useState<string[]>([]);
  const [reviewUncertain, setReviewUncertain] = useState(false);
  const [notice, setNotice] = useState("");
  const history = useQuery({ queryKey: ["profile-runs", persona.id], queryFn: () => get<ProfileRun[]>(path, { limit: 20 }) });
  const id = selectedId ?? history.data?.[0]?.id;
  const detail = useQuery({ queryKey: ["profile-run", persona.id, id], queryFn: () => get<ProfileRun>(`${path}/${id}`), enabled: !!id, refetchInterval: (q) => pollOperations(operationBusy(q.state.data, q.state.data?.status === "queued" || q.state.data?.status === "running"), q.state.error) });
  const run = detail.data;
  useEffect(() => {
    if (!run) return;
    qc.setQueryData<ProfileRun[]>(["profile-runs", persona.id], (rows) => rows?.map((row) => row.id === run.id ? run : row));
  }, [run, qc, persona.id]);
  const intent = me ? pendingOperationIntent<StartBody>(me.id, path) : null;
  const pending = intent?.body;
  const matchingIntent = !!pending && pending.version_id === version?.id;
  const refreshVersion = async (versionId = version?.id) => {
    if (!versionId) return;
    const updated = await get<VersionDetail>(`/personas/${persona.id}/versions/${versionId}`);
    qc.setQueryData(["persona-version", updated.id], updated);
    void qc.invalidateQueries({ queryKey: ["persona", persona.id] });
    void qc.invalidateQueries({ queryKey: ["persona-history", persona.id] });
    void qc.invalidateQueries({ queryKey: ["personas"] });
  };
  const start = useMutation({
    mutationFn: (body: StartBody) => postOperationIntent<ProfileRun>(me?.id ?? "", path, { body }),
    retry: false,
    onSettled: () => { startLock.current = false; },
    onSuccess: (data) => { if (data.mode === "refine") studio?.onRefineStarted?.(data.id); setSelectedId(data.id); setPaths(null); setSections([]); setNotice(data.mode === "refine" ? "" : "Подготовка поставлена в очередь. Можно продолжать работу."); qc.setQueryData(["profile-run", persona.id, data.id], data); void history.refetch(); },
    onError: (error) => { if (error instanceof ApiError && error.code === "revision_conflict") void refreshVersion().catch(() => undefined); },
  });
  const apply = useMutation({
    mutationFn: async () => {
      if (!run || !version) throw new Error("Результат недоступен");
      setBusy(true);
      return post<Review>(`${path}/${run.id}/apply`, {
        expected_revision: version.revision,
        ...(run.mode ? paths !== null ? { paths } : {} : { sections }),
      });
    },
    retry: false,
    onSettled: () => { applyLock.current = false; },
    onSuccess: async (result) => {
      setReviewUncertain(true);
      qc.setQueryData<ProfileRun>(["profile-run", persona.id, run?.id], (previous) => previous ? { ...previous, review: result } : previous);
      if (result.applied_version_id) studio?.onApplied(result.applied_version_id);
      try {
        await refreshVersion(result.applied_version_id);
        setReviewUncertain(false);
        setNotice("Решение сохранено. Ревизия черновика: " + (result.applied_revision ?? result.revision) + ".");
        void history.refetch();
      } catch {
        setNotice("Решение сохранено, но прочитать обновлённый паспорт не удалось. Нажмите «Обновить данные».");
      } finally { setBusy(false); }
    },
    onError: async (error) => {
      if (error instanceof ApiError && (error.status === 0 || error.status === 408 || error.status >= 500 || error.code === "profile_already_applied")) {
        setReviewUncertain(true);
        try {
          const updated = await detail.refetch({ throwOnError: true });
          const appliedVersion = updated.data?.review?.applied_version_id;
          if (appliedVersion) studio?.onApplied(appliedVersion);
          await refreshVersion(appliedVersion);
          setReviewUncertain(false);
        }
        catch { setNotice("Не удалось проверить результат применения. Повторите чтение перед новым решением."); }
      } else if (error instanceof ApiError && error.code === "revision_conflict") {
        try { await refreshVersion(); } catch { setNotice("Не удалось обновить паспорт. Повторите чтение."); setReviewUncertain(true); }
      }
      setBusy(false);
    },
  });
  const refresh = async () => {
    setReviewUncertain(true);
    try { await Promise.all([id ? detail.refetch({ throwOnError: true }) : undefined, history.refetch({ throwOnError: true }), refreshVersion()]); setReviewUncertain(false); setNotice(""); }
    catch { setNotice("Не удалось обновить данные. Попробуйте ещё раз."); }
  };
  const canEdit = persona.capabilities.can_edit && version?.state === "draft";
  const blocked = history.data?.some((row) => {
    const op = row.operation;
    // Keep the original charge unknown in history. A successful child clears only its own parent.
    if (op?.state === "unknown" && row.mode === "rebuild") {
      return !history.data.some((child) =>
        child.operation?.parent_id === op.id && child.operation.state === "done"
        && child.status === "done" && child.version_id === row.version_id && child.mode === "rebuild"
      );
    }
    return operationBusy(row, row.status === "queued" || row.status === "running") || blocksOperationStart(row);
  });
  const canStart = !!canEdit && !!version && !dirty && !busy && !start.isPending && !history.isLoading && !history.error
    && (!blocked || matchingIntent) && (!pending || matchingIntent) && !intent?.paymentUncertain
    && (!studio || persona.ai_configured || matchingIntent);
  const legend = persona.source_materials.some((s) => s.kind === "original_legend");
  const staleRefine = run?.mode === "refine" && run.base_revision !== version?.revision;
  const applicable = !staleRefine && !!canEdit && !dirty && !busy && !apply.isPending && !detail.error && !reviewUncertain
    && !!run?.result && run.status === "done" && !run.review && run.skill_draft_revision == null && run.version_id === version?.id;
  const canApply = applicable && (run?.mode !== "refine" || !!paths?.length) && (run?.mode
    ? !!version && !!run.result && (paths?.length ?? Number(hasStudioSelection(run.result, version, run.mode, run.protected_paths, schema))) > 0
    : sections.length > 0);
  const doApply = () => {
    if (!canApply || applyLock.current) return;
    applyLock.current = true;
    setConfirmRebuild(false);
    apply.mutate();
  };
  const doStart = (body: StartBody) => {
    if (!canStart || startLock.current) return;
    startLock.current = true;
    start.mutate(body);
  };
  const startBody = (selected?: string[]): StartBody => pending ?? { version_id: version!.id, expected_revision: version!.revision, ...(selected ? { sections: selected } : {}) };
  const [showModes, setShowModes] = useState(false);
  if (studio?.refineId && !pending) return <section className="panel space-y-4 p-5">
    <h2 className="text-lg font-semibold">Доработать персонажа с ИИ</h2>
    <p>ИИ сверит замечания с легендой и текущим паспортом. Предложит изменения биографии, характера и связанных полей.</p>
    <p className="text-sm text-muted">Один платный запуск. Вы увидите, что изменится, и выберете правки. До принятия паспорт останется прежним.</p>
    {blocked && <p role="alert">Предыдущая операция ещё выполняется или требует решения. Проверьте историю формирования.</p>}
    {history.error && <button className="btn-secondary" onClick={() => void history.refetch()}>Обновить историю</button>}
    {!legend && <p role="alert">Для доработки нужна исходная легенда.</p>}
    {start.error && <p role="alert">{explain(start.error)}</p>}
    <button className="btn-primary" disabled={!canStart || !legend} onClick={() => doStart({
      ...startBody(), mode: "refine", validation_id: studio.refineId,
    })}>{start.isPending ? "Ставим в очередь…" : "Подготовить изменения · платно"}</button>
  </section>;
  return <div className="space-y-4">
    {studio && run?.mode === "refine" && !pending && !showModes ?
      <button className="btn-ghost btn-sm" onClick={() => setShowModes(true)}>Другие способы формирования</button>
      : studio ? <section className="panel space-y-3 p-4 sm:p-6">
      <h2 className="text-lg font-semibold">Сформировать профиль</h2>
      <p className="text-sm text-muted">Один запуск готовит цельное описание, характеристики и все девять разделов. Применение только после вашего просмотра. Запуск может быть платным.</p>
      {studio.initialFailure && !history.data?.length && <p className="text-sm text-warning">Карточка создана. Не удалось подтвердить запуск формирования. Его можно повторить здесь.</p>}
      {!legend && <p className="text-sm text-warning">Для формирования нужно исходное описание, сохранённое при создании личности.</p>}
      {dirty && <p className="text-sm text-warning">Сначала сохраните ручные правки.</p>}
      {blocked && !pending && <p className="text-sm text-warning">Предыдущая операция ещё выполняется или требует решения.</p>}
      {intent?.paymentUncertain && <p className="text-sm text-warning">Исход предыдущего запуска неизвестен. Обновите результаты и проверьте его состояние.</p>}
      {pending && !matchingIntent && <p className="text-sm text-warning">Для повторной отправки выберите версию предыдущего запуска.</p>}
      {!persona.ai_configured && !pending && <p className="text-sm text-muted">Формирование сейчас недоступно.</p>}
      {canEdit && (pending ? <button className="btn-secondary" disabled={!canStart} onClick={() => doStart(pending)}>Повторить отправку</button>
        : <div className="grid gap-3 sm:grid-cols-2">
          <div className="space-y-2 rounded-ui border border-line p-3">
            <h3 className="text-sm font-semibold">Дополнить текущий паспорт</h3>
            <p className="text-sm text-muted">Опирается на текущее содержание и защищает ручные правки.</p>
            <button className="btn-primary btn-sm" disabled={!canStart || !legend}
              onClick={() => doStart({ ...startBody(), mode: "complete" })}>Подготовить дополнение</button>
          </div>
          <div className="space-y-2 rounded-ui border border-line p-3">
            <h3 className="text-sm font-semibold">Пересобрать из исходного описания</h3>
            <p className="text-sm text-muted">Готовит новый вариант с нуля. Текущий паспорт сохранится до подтверждения замены.</p>
            <button className="btn-secondary btn-sm" disabled={!canStart || !legend}
              onClick={() => doStart({ ...startBody(), mode: "rebuild" })}>Подготовить пересборку</button>
          </div>
        </div>)}
      {!!start.error && <p className="text-sm text-danger" role="alert">{explain(start.error)}</p>}
    </section> : <ProfileStartForm schema={schema} legend={legend} dirty={dirty} blocked={!!blocked} canEdit={!!canEdit}
      canStart={canStart} pending={!!pending} onStart={(selected) => doStart(startBody(selected))} error={start.error} />}
    <section className="panel space-y-3 p-5">
      <div className="flex flex-wrap items-center justify-between gap-2"><h2 className="text-lg font-semibold">{run?.mode === "refine" ? "Изменения по замечаниям" : "Предложения и история"}</h2><button className="btn-secondary btn-sm" disabled={busy} onClick={() => void refresh()}>Обновить данные</button></div>
      <EditorLoadState resource="историю подготовки" query={history} empty={history.data && !history.data.length ? "Подготовка ещё не запускалась" : undefined} />
      {history.data && history.data.length > 0 && <label className="block text-sm">Результат<select className="input mt-1" value={id ?? ""} onChange={(e) => { setSelectedId(e.target.value); setPaths(null); setSections([]); setNotice(""); }} disabled={busy}>{history.data.map((r) => <option key={r.id} value={r.id}>{fmtDateTime(r.created_at)} · {r.review ? "решение сохранено" : r.operation ? ({ held: "приостановлено", queued: "в очереди", running: "выполняется", retry: "ожидание повтора", unknown: "исход неизвестен", done: "готово", failed: "ошибка" }[r.operation.state]) : r.status === "done" ? "готово" : r.status === "failed" ? "ошибка" : "выполняется"}</option>)}</select></label>}
      {id && <EditorLoadState resource="результат подготовки" query={detail} />}
      {notice && <p className="text-sm text-muted" role="status">{notice}</p>}
      {run?.operation && <p className="text-sm">Состояние: <OperationLabel operation={run.operation} /></p>}
      {run?.confirmed_cost_rub !== undefined && <p className="text-sm text-muted">Подтверждённые расходы: {run.confirmed_cost_rub} ₽{run.cost_uncertain ? " · Есть расходы с неизвестной стоимостью" : ""}</p>}
      {run?.operation && <OperationStatus operation={run.operation} refresh={() => { void detail.refetch(); void history.refetch(); }} readError={detail.error} allowRetry={!dirty && !busy} />}
      {run && !run.operation && run.status === "failed" && <p className="text-sm text-danger">Подготовить профиль не удалось. Попробуйте ещё раз.</p>}
      {run && !run.operation && ["queued", "running"].includes(run.status) && <p className="text-sm text-muted">Подготовка выполняется. Можно продолжать работу.</p>}
      {run?.result && !detail.error && run.mode && <>
        <p className="text-sm text-muted">{run.mode === "refine" ? "Доработка по замечаниям" : run.mode === "rebuild" ? "Предпросмотр пересборки" : "Предпросмотр дополнения"} · исходная ревизия {run.base_revision}{version && run.version_id === version.id && " · текущая ревизия " + version.revision}</p>
        {run.review && <ReviewSummary review={run.review} schema={schema} />}
        {run.mode === "refine" && run.review && studio && <button className="btn-primary" onClick={() => studio.onFinding("portrait")}>К паспорту</button>}
        {!run.review && run.version_id !== version?.id && <p className="text-sm text-warning">Выберите в шапке версию, для которой создано предложение.</p>}
        {staleRefine && !run.review && <p role="alert">Черновик изменился. Эти предложения больше нельзя применить.</p>}
        <StudioPreview result={run.result} version={run.version_id === version?.id ? version : undefined}
          mode={run.mode} protectedPaths={run.protected_paths} schema={schema} selection={paths}
          select={setPaths} editable={applicable} onFinding={studio?.onFinding} />
        {canEdit && !run.review && <button className="btn-primary" disabled={!canApply} onClick={() => run.mode === "rebuild" ? setConfirmRebuild(true) : doApply()}>
          {run.mode === "refine" ? "Принять выбранное в новый черновик" : run.mode === "rebuild" ? "Применить как новый черновик" : "Применить выбранное"}
        </button>}
        {!!apply.error && !run.review && <p role="alert" className="text-sm text-danger">{explain(apply.error)}</p>}
      </>}
      {confirmRebuild && <Modal open onOpenChange={setConfirmRebuild} title="Заменить текущий черновик?"
        description="Будет создан новый черновик из выбранных предложений. Предыдущий паспорт целиком останется в истории. Активная версия не изменится.">
        <div className="flex flex-wrap justify-end gap-2">
          <button className="btn-secondary" onClick={() => setConfirmRebuild(false)}>Отмена</button>
          <button className="btn-primary" disabled={!canApply} onClick={doApply}>Заменить черновик</button>
        </div>
      </Modal>}
      {run?.result && !detail.error && !run.mode && <ProfileReview run={run} result={run.result} schema={schema} version={version}
        canEdit={!!canEdit} canApply={canApply} busy={busy} sections={sections} setSections={setSections}
        onApply={doApply} error={apply.error} />}


    </section>
  </div>;
}

function ProfileStartForm({ schema, legend, dirty, blocked, canEdit, canStart, pending, onStart, error }: {
  schema: PassportSchema; legend: boolean; dirty: boolean; blocked: boolean; canEdit: boolean;
  canStart: boolean; pending: boolean; onStart: (sections?: string[]) => void; error: unknown;
}) {
  const [repeatSection, setRepeatSection] = useState(schema.sections[0]?.key ?? "");
  return <section className="panel space-y-3 p-5">
      <h2 className="text-lg font-semibold">Подготовить черновик профиля</h2>
      <p className="text-sm text-muted">ИИ предложит сведения по исходному описанию. Ничего не изменится в паспорте до вашего решения. Запуск может быть платным.</p>
      {!legend && <p className="text-sm text-warning">Для подготовки нужно сохранённое исходное описание.</p>}
      {dirty && <p className="text-sm text-warning">Сначала сохраните ручные изменения паспорта.</p>}
      {blocked && !pending && <p className="text-sm text-warning">Предыдущая подготовка ещё выполняется или требует решения. Проверьте её состояние.</p>}
      {canEdit && <div className="flex flex-wrap items-end gap-3">
        <button className="btn-primary" disabled={!canStart || (!legend && !pending)} onClick={() => onStart()}>{pending ? "Повторить отправку запроса" : "Подготовить все разделы"}</button>
        {!pending && <><label className="text-sm">Повторить отдельный раздел<select className="input mt-1" value={repeatSection} onChange={(e) => setRepeatSection(e.target.value)}>{schema.sections.map((s) => <option key={s.key} value={s.key}>{s.title}</option>)}</select></label><button className="btn-secondary" disabled={!canStart || !legend || !repeatSection} onClick={() => onStart([repeatSection])}>Подготовить раздел</button></>}
      </div>}
      {!!error && <p className="text-sm text-danger" role="alert">{explain(error)}</p>}
    </section>;
}

function ProfileReview({ run, result, schema, version, canEdit, canApply, busy, sections, setSections, onApply, error }: {
  run: ProfileRun; result: NonNullable<ProfileRun["result"]>; schema: PassportSchema; version?: VersionDetail;
  canEdit: boolean; canApply: boolean; busy: boolean; sections: string[]; setSections: (value: string[]) => void;
  onApply: () => void; error: unknown;
}) {
  return <>
        <p className="text-sm text-muted">{run.review ? "Ниже показаны исходные предложения. Текущее содержимое паспорта отображается рядом." : "Предложения ещё не являются сохранёнными данными паспорта. Можно принять выбранные разделы один раз; остальные останутся без изменений."}</p>
        {run.version_id !== version?.id && <p className="text-sm text-warning">Результат относится к другой версии паспорта. Выберите её в шапке карточки.</p>}
        {run.skill_draft_revision != null && <p className="text-sm text-warning">Это тест черновика навыка. Такой результат нельзя применить.</p>}
        {run.review && <ReviewSummary review={run.review} schema={schema} />}
        {!run.review && canEdit && <a className="text-sm text-accent underline" href="#apply-profile">Перейти к принятию разделов</a>}
        <div className="space-y-3">{schema.sections.filter((section) => run.sections.includes(section.key)).map((section) => <ProfileSection key={section.key} section={section} run={run} version={version} selected={sections} setSelected={setSections} busy={busy} />)}</div>
        {result.unknown_paths.length > 0 && <div><h3 className="font-semibold">Пробелы</h3><ul className="list-disc pl-5 text-sm text-muted">{result.unknown_paths.map((p) => <li key={p}>{fieldMeta(schema, p).section}: {fieldMeta(schema, p).label}</li>)}</ul></div>}
        <Findings title="Противоречия" items={result.conflicts} schema={schema} /><Findings title="Уточняющие вопросы" items={result.questions} schema={schema} />
        {!run.review && canEdit && <><p className="text-sm text-muted">Выбрано разделов: {sections.length}. Ручные правки и данные исходного описания защищены. Применённый паспорт останется черновиком и потребует обычного утверждения.</p><button id="apply-profile" className="btn-primary" disabled={!canApply} onClick={() => onApply()}>{busy ? "Сохраняем решение…" : "Принять выбранные разделы"}</button></>}
        {!!error && !run.review && <p className="text-sm text-danger" role="alert">{explain(error)}</p>}
      </>;
}

function ProfileSection({ section, run, version, selected, setSelected, busy }: {
  section: PassportSchema["sections"][number]; run: ProfileRun; version?: VersionDetail;
  selected: string[]; setSelected: (sections: string[]) => void; busy: boolean;
}) {
  const suggested = run.result?.sections[section.key];
  if (!suggested) return null;
  const sameVersion = run.version_id === version?.id;
  const saved = sameVersion ? version?.passport.sections[section.key] : undefined;
  return <section className="rounded-ui border border-line p-4">
    <label className="flex cursor-pointer items-start gap-2">{!run.review && <input type="checkbox" aria-label={`Принять раздел ${section.title}`} checked={selected.includes(section.key)} disabled={busy} onChange={(e) => setSelected(e.target.checked ? [...selected, section.key] : selected.filter((key) => key !== section.key))} />}<span className="font-semibold">{section.title}</span></label>
    <div className="mt-3 space-y-3">{section.fields.filter((field) => suggested.fields[field.key]).map((field) => {
      const candidate = suggested.fields[field.key];
      const path = `${section.key}.${field.key}`;
      return <div key={field.key} className="text-sm"><div className="font-medium">{field.label}</div><p className="text-muted">Сохранено: {sameVersion ? valueText(saved?.fields[field.key]?.value) : "выберите версию запуска"}</p><p>{candidate.kind === "source" ? "Из описания" : candidate.kind === "hypothesis" ? "Гипотеза ИИ" : "Пробел"}: {valueText(candidate.value)}</p>{candidate.quote && <p className="text-muted">Цитата: «{candidate.quote}»</p>}{run.protected_paths.includes(path) && <p className="text-warning">Ручное значение защищено от замены.</p>}</div>;
    })}
      {suggested.narrative_hypothesis && <div className="text-sm"><div className="font-medium">Описание раздела</div><p className="text-muted">Сохранено: {sameVersion ? valueText(saved?.narrative) : "выберите версию запуска"}</p><p>Гипотеза ИИ: {suggested.narrative_hypothesis}</p>{run.protected_paths.includes(`${section.key}.narrative`) && <p className="text-warning">Ручное описание защищено от замены.</p>}</div>}
    </div>
  </section>;
}

function Findings({ title, items, schema }: { title: string; items: Finding[]; schema: PassportSchema }) {
  if (!items.length) return null;
  return <div><h3 className="font-semibold">{title}</h3><ul className="list-disc space-y-2 pl-5 text-sm">{items.map((item, index) => <li key={index}>{item.text}{item.paths.length > 0 && <span className="text-muted"> · {item.paths.map((p) => `${fieldMeta(schema, p).section}: ${fieldMeta(schema, p).label}`).join(", ")}</span>}</li>)}</ul></div>;
}
function ReviewSummary({ review, schema }: { review: Review; schema: PassportSchema }) {
  return <div className="rounded-ui border border-line bg-elevated p-3 text-sm"><p className="font-semibold">Решение сохранено</p><p>Обновлено полей: {review.applied_paths.length}.</p>{Object.entries(review.skipped_paths).length > 0 && <><p className="mt-2">Не изменено:</p><ul className="list-disc pl-5">{Object.entries(review.skipped_paths).map(([path, reason]) => <li key={path}>{studioPathLabel(schema, path)} — {skipReason[reason] ?? "изменение пропущено"}</li>)}</ul></>}</div>;
}
