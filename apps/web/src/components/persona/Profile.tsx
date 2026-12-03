import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { ApiError, get, pendingOperationIntent, post, postOperationIntent } from "../../api/client";
import type { OperationView, PassportSchema, PersonaDetail, VersionDetail } from "../../api/types";
import { useAuth } from "../../lib/auth";
import { fmtDateTime } from "../../lib/format";
import { EditorLoadState } from "../EditorLoadState";
import { OperationLabel, OperationStatus, blocksOperationStart, operationBusy, operationError, pollOperations } from "../OperationStatus";
import { fieldMeta } from "./AiWork";

type Evidence = { kind: "source" | "hypothesis" | "unknown"; value: string | string[] | null; quote: string | null };
type Finding = { paths: string[]; text: string };
type Review = { revision: number; applied_paths: string[]; skipped_paths: Record<string, string> };
type ProfileRun = {
  id: string; version_id: string; base_revision: number; sections: string[]; protected_paths: string[];
  skill_draft_revision: number | null; status: string; operation: OperationView | null; created_at: string;
  confirmed_cost_rub?: string; cost_uncertain?: boolean;
  review: Review | null; result: { sections: Record<string, { fields: Record<string, Evidence>; narrative_hypothesis: string | null }>; unknown_paths: string[]; conflicts: Finding[]; questions: Finding[] } | null;
};
type StartBody = { version_id: string; expected_revision: number; sections?: string[] };
const skipReason: Record<string, string> = { manual: "сохранена ручная правка", changed: "значение изменилось после запуска", source: "сохранено исходное сведение", unknown: "данных нет" };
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

export function ProfileTab({ persona, schema, version, dirty, busy, setBusy }: {
  persona: PersonaDetail; schema: PassportSchema; version?: VersionDetail; dirty: boolean; busy: boolean; setBusy: (value: boolean) => void;
}) {
  const { me } = useAuth();
  const qc = useQueryClient();
  const path = `/personas/${persona.id}/profile-runs`;
  const [selectedId, setSelectedId] = useState<string | null>(null);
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
  const pending = me ? pendingOperationIntent<StartBody>(me.id, path)?.body : undefined;
  const refreshVersion = async () => {
    if (!version) return;
    const updated = await get<VersionDetail>(`/personas/${persona.id}/versions/${version.id}`);
    qc.setQueryData(["persona-version", updated.id], updated);
    void qc.invalidateQueries({ queryKey: ["persona", persona.id] });
    void qc.invalidateQueries({ queryKey: ["persona-history", persona.id] });
    void qc.invalidateQueries({ queryKey: ["personas"] });
  };
  const start = useMutation({
    mutationFn: (body: StartBody) => postOperationIntent<ProfileRun>(me?.id ?? "", path, { body }),
    onSuccess: (data) => { setSelectedId(data.id); setSections([]); setNotice("Подготовка поставлена в очередь. Можно продолжать работу."); qc.setQueryData(["profile-run", persona.id, data.id], data); void history.refetch(); },
    onError: (error) => { if (error instanceof ApiError && error.code === "revision_conflict") void refreshVersion().catch(() => undefined); },
  });
  const apply = useMutation({
    mutationFn: async () => {
      if (!run || !version) throw new Error("Результат недоступен");
      setBusy(true);
      return post<Review>(`${path}/${run.id}/apply`, { expected_revision: version.revision, sections });
    },
    onSuccess: async () => {
      setReviewUncertain(true);
      try { await refreshVersion(); await detail.refetch({ throwOnError: true }); setReviewUncertain(false); setNotice("Решение сохранено. Паспорт обновлён и остаётся черновиком."); void history.refetch(); }
      catch { setNotice("Решение отправлено, но обновить данные не удалось. Повторите чтение результата и паспорта."); }
      finally { setBusy(false); }
    },
    onError: async (error) => {
      if (error instanceof ApiError && (error.status === 0 || error.status === 408 || error.status >= 500 || error.code === "profile_already_applied")) {
        setReviewUncertain(true);
        try { await detail.refetch({ throwOnError: true }); await refreshVersion(); setReviewUncertain(false); }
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
  const blocked = history.data?.some((r) => operationBusy(r, r.status === "queued" || r.status === "running") || blocksOperationStart(r));
  const canStart = !!canEdit && !!version && !dirty && !busy && !start.isPending && !history.isLoading && !history.error && (!blocked || !!pending);
  const legend = persona.source_materials.some((s) => s.kind === "original_legend");
  const canApply = !!canEdit && !dirty && !busy && !detail.error && !reviewUncertain && !!run?.result && run.status === "done" && !run.review && run.skill_draft_revision == null && run.version_id === version?.id && sections.length > 0;
  const startBody = (selected?: string[]): StartBody => pending ?? { version_id: version!.id, expected_revision: version!.revision, ...(selected ? { sections: selected } : {}) };
  return <div className="space-y-4">
    <ProfileStartForm schema={schema} legend={legend} dirty={dirty} blocked={!!blocked} canEdit={!!canEdit}
      canStart={canStart} pending={!!pending} onStart={(selected) => start.mutate(startBody(selected))} error={start.error} />
    <section className="panel space-y-3 p-5">
      <div className="flex flex-wrap items-center justify-between gap-2"><h2 className="text-lg font-semibold">Предложения и история</h2><button className="btn-secondary btn-sm" disabled={busy} onClick={() => void refresh()}>Обновить данные</button></div>
      <EditorLoadState resource="историю подготовки" query={history} empty={history.data && !history.data.length ? "Подготовка ещё не запускалась" : undefined} />
      {history.data && history.data.length > 0 && <label className="block text-sm">Результат<select className="input mt-1" value={id ?? ""} onChange={(e) => { setSelectedId(e.target.value); setSections([]); setNotice(""); }} disabled={busy}>{history.data.map((r) => <option key={r.id} value={r.id}>{fmtDateTime(r.created_at)} · {r.review ? "решение сохранено" : r.operation ? ({ held: "приостановлено", queued: "в очереди", running: "выполняется", retry: "ожидание повтора", unknown: "исход неизвестен", done: "готово", failed: "ошибка" }[r.operation.state]) : r.status === "done" ? "готово" : r.status === "failed" ? "ошибка" : "выполняется"}</option>)}</select></label>}
      {id && <EditorLoadState resource="результат подготовки" query={detail} />}
      {notice && <p className="text-sm text-muted" role="status">{notice}</p>}
      {run?.operation && <p className="text-sm">Состояние: <OperationLabel operation={run.operation} /></p>}
      {run?.confirmed_cost_rub !== undefined && <p className="text-sm text-muted">Подтверждённые расходы: {run.confirmed_cost_rub} ₽{run.cost_uncertain ? " · Есть расходы с неизвестной стоимостью" : ""}</p>}
      {run?.operation && <OperationStatus operation={run.operation} refresh={() => { void detail.refetch(); void history.refetch(); }} readError={detail.error} allowRetry={!dirty && !busy} />}
      {run && !run.operation && run.status === "failed" && <p className="text-sm text-danger">Подготовить профиль не удалось. Попробуйте ещё раз.</p>}
      {run && !run.operation && ["queued", "running"].includes(run.status) && <p className="text-sm text-muted">Подготовка выполняется. Можно продолжать работу.</p>}
      {run?.result && <ProfileReview run={run} result={run.result} schema={schema} version={version}
        canEdit={!!canEdit} canApply={canApply} busy={busy} sections={sections} setSections={setSections}
        onApply={() => apply.mutate()} error={apply.error} />}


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
  return <div className="rounded-ui border border-line bg-elevated p-3 text-sm"><p className="font-semibold">Решение сохранено</p><p>Обновлено полей: {review.applied_paths.length}.</p>{Object.entries(review.skipped_paths).length > 0 && <><p className="mt-2">Не изменено:</p><ul className="list-disc pl-5">{Object.entries(review.skipped_paths).map(([path, reason]) => <li key={path}>{fieldMeta(schema, path).section}: {fieldMeta(schema, path).label} — {skipReason[reason] ?? "изменение пропущено"}</li>)}</ul></>}</div>;
}
