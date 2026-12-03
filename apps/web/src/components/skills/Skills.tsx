import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { ApiError, get, pendingOperationIntent, post, postOperationIntent, put } from "../../api/client";
import type { KnowledgeItem, OperationView, Page } from "../../api/types";
import { useAuth } from "../../lib/auth";
import { useUnsavedChanges } from "../../lib/useUnsavedChanges";
import { EditorLoadState } from "../EditorLoadState";
import { OPERATION_LABEL, OperationStatus, operationBusy, operationError, pollOperations } from "../OperationStatus";
import { UnsavedChangesDialog } from "../UnsavedChangesDialog";
import { EmptyState, Field, Pagination } from "../ui";

type Section = "known_facts" | "unverified_claims" | "conflicts" | "open_questions" | "gaps";
type Definition = { instruction: string; input_schema: { min_materials: number; max_materials: number; max_material_chars: number; max_total_chars: number }; output_schema: { max_summary_chars: number; max_items_per_section: number; required_sections: Section[] } };
type Entry = { slug: string; title: string; description: string };
type Version = { label: string; source_revision: number | null; definition: Definition; input_json_schema: unknown; output_json_schema: unknown };
type Skill = { skill: Entry; draft: ({ revision: number } & Omit<Version, "label" | "source_revision">) | null; published: Version[]; active: string; previous: string | null };
type Ref = { material: string; quote: string };
type Item = { text: string; reason?: string; refs?: Ref[] };
type Run = { id: string; title: string; version: string; draft_revision: number | null; model: string | null; created_at: string; status: string; confirmed_cost_rub: string; cost_uncertain: boolean; operation: OperationView | null; result: { card: { summary: string; known_facts: Item[]; unverified_claims: Item[]; conflicts: Item[]; open_questions: string[]; gaps: string[]; understood_reason: string }; sources: { ref: string; material_id: string; title: string; text_sha256: string }[] } | null };
const sections: [Section, string][] = [["known_facts", "Сведения с цитатами"], ["unverified_claims", "Неподтверждённые сведения"], ["conflicts", "Расхождения"], ["open_questions", "Открытые вопросы"], ["gaps", "Пробелы"]];
const copy = (d: Definition): Definition => JSON.parse(JSON.stringify(d)) as Definition;
const message = (e: unknown) => e instanceof ApiError && e.code === "skill_version_conflict" ? "Данные изменились у другого сотрудника. Сверьте изменения и подтвердите новое действие." : operationError(e, true);

function runCost(run: Run) {
  const [whole, fraction] = run.confirmed_cost_rub.split(".");
  const decimals = fraction?.replace(/0+$/, "");
  const amount = decimals ? `${whole},${decimals}` : whole;
  return `Подтверждено ${amount} ₽${run.cost_uncertain ? " · Есть расходы с неизвестной стоимостью" : ""}`;
}

export function SkillsCatalog() {
  const q = useQuery({ queryKey: ["skills"], queryFn: () => get<Entry[]>("/skills") });
  const profiles = useQuery({ queryKey: ["skills", "persona-profile"], queryFn: () => get<Entry[]>("/skills", { input_kind: "persona_profile" }) });
  if (!q.data) return <EditorLoadState resource="навыки" query={q} empty="Навыков пока нет" />;
  if (!q.data.length && profiles.isLoading) return <EditorLoadState resource="навыки профиля" query={profiles} />;
  if (!q.data.length && profiles.error) return <EditorLoadState resource="навыки профиля" query={profiles} />;
  if (!q.data.length && !profiles.data?.length) return <EmptyState title="Навыков пока нет" />;
  return <div className="space-y-3">{profiles.error && <EditorLoadState resource="навыки профиля" query={profiles} />}{[...q.data, ...(profiles.data ?? []).filter((entry) => !q.data.some((item) => item.slug === entry.slug))].map((s) => <Link className="panel block p-5 hover:border-accent/40" to={`/lab/skills/${s.slug}`} key={s.slug}><h2 className="font-semibold">{s.title}</h2><p className="mt-1 text-sm text-muted">{s.description}</p></Link>)}</div>;
}

export function SkillEditor() {
  const { slug = "" } = useParams();
  return <SkillWorkspace key={slug} slug={slug} />;
}

function SkillWorkspace({ slug }: { slug: string }) {
  const path = `/skills/${encodeURIComponent(slug)}`;
  const { can } = useAuth();
  const qc = useQueryClient();
  const q = useQuery({ queryKey: ["skill", slug], queryFn: () => get<Skill>(path) });
  const [edit, setEdit] = useState<{ definition: Definition; base: Definition; revision: number } | null>(null);
  const [view, setView] = useState("draft");
  const [pendingView, setPendingView] = useState<string | null>(null);
  const [conflict, setConflict] = useState(false);
  const [notice, setNotice] = useState("");
  const [runId, setRunId] = useState<string | null>(null);
  const [historyOffset, setHistoryOffset] = useState(0);
  const dirty = !!edit && JSON.stringify(edit.definition) !== JSON.stringify(edit.base);
  const blocker = useUnsavedChanges(dirty);
  const canEdit = can("topic.edit");
  const profileSkill = slug === "persona-profile";
  const canRun = !profileSkill && canEdit && can("knowledge.read");
  const canPublish = can("topic.approve");
  const state = q.data;
  const active = state?.published.find((v) => v.label === state.active);
  const selected = view === "draft" ? state?.draft ?? active : state?.published.find((v) => v.label === view);
  const definition = view === "draft" && edit ? edit.definition : selected?.definition;
  const update = (d: Definition) => { if (!definition || !state) return; setEdit({ definition: d, base: edit?.base ?? copy(definition), revision: edit?.revision ?? state.draft?.revision ?? 0 }); };
  const onConflict = (error: unknown) => { if (error instanceof ApiError && error.code === "skill_version_conflict") { setConflict(true); void q.refetch(); } };
  const save = useMutation({ mutationFn: () => put<Skill>(`${path}/draft`, { expected_revision: edit?.revision ?? state?.draft?.revision ?? 0, definition }), onSuccess: (data) => { qc.setQueryData(["skill", slug], data); setEdit(null); setConflict(false); setNotice("Черновик сохранён."); }, onError: onConflict });
  const action = useMutation({ mutationFn: ({ suffix, body }: { suffix: string; body: unknown }) => post<Skill>(`${path}/${suffix}`, body), onSuccess: (data) => { qc.setQueryData(["skill", slug], data); setConflict(false); setNotice("Изменения версий сохранены."); }, onError: onConflict });
  const history = useQuery({ queryKey: ["skill-runs", slug, historyOffset], queryFn: () => get<Run[]>(`${path}/runs`, { limit: 20, offset: historyOffset }), enabled: !profileSkill && can("topic.read_all") && can("knowledge.read") });
  const selectedRun = useQuery({ queryKey: ["skill-run", slug, runId], queryFn: () => get<Run>(`${path}/runs/${runId}`), enabled: !!runId && can("knowledge.read"), refetchInterval: (query) => pollOperations(operationBusy(query.state.data), query.state.error) });
  useEffect(() => {
    if (!selectedRun.data) return;
    const selected = selectedRun.data;
    qc.setQueryData<Run[]>(["skill-runs", slug, historyOffset], (rows) => rows?.map((row) => row.id === selected.id ? selected : row));
  }, [selectedRun.data, qc, slug, historyOffset]);
  const next = () => { if (blocker.state === "blocked") blocker.proceed(); else if (pendingView) { setView(pendingView); setPendingView(null); } };
  const stay = () => { if (blocker.state === "blocked") blocker.reset(); setPendingView(null); };
  const dialog = <UnsavedChangesDialog open={blocker.state === "blocked" || pendingView !== null} description="Сохраните инструкцию перед переходом или продолжите редактирование." saving={save.isPending} error={save.error ? message(save.error) : undefined} onStay={stay} onDiscard={() => { setEdit(null); next(); }} onSave={() => save.mutate(undefined, { onSuccess: next })} />;
  if (!state) return <>{<EditorLoadState resource="навык" query={q} empty="Навык не найден" />}{dialog}</>;
  return <div className="space-y-5">
    <Link className="text-sm text-muted hover:text-fg" to="/lab/skills">← Все навыки</Link>
    <div><h2 className="text-xl font-semibold">{state.skill.title}</h2><p className="text-sm text-muted">{state.skill.description}</p><p className="mt-2 text-sm">Рабочая версия: <strong>{state.active}</strong>{state.previous && ` · предыдущая: ${state.previous}`}</p></div>
    {q.error && <EditorLoadState resource="навык" query={q} />}
    {notice && <p className="text-sm text-success" role="status">{notice}</p>}
    {conflict && <div className="panel border-warning/40 p-4 text-sm" role="alert"><p>Данные изменились у другого сотрудника. Ваш ввод сохранён на экране. Сверьте актуальную ревизию и подтвердите новое действие.</p>{edit ? <button className="btn-secondary btn-sm mt-2" disabled={q.isFetching || !!q.error} onClick={() => { setEdit({ ...edit, revision: state.draft?.revision ?? 0 }); setConflict(false); }}>Использовать мой текст с актуальной ревизией {state.draft?.revision ?? 0}</button> : <button className="btn-secondary btn-sm mt-2" disabled={q.isFetching || !!q.error} onClick={() => setConflict(false)}>Я сверил актуальное состояние</button>}</div>}
    <div className="panel space-y-4 p-5">
      <div className="flex flex-wrap items-end justify-between gap-3"><Field label="Версия для просмотра" htmlFor="skill-version"><select id="skill-version" className="input" value={view} onChange={(e) => { if (dirty) setPendingView(e.target.value); else setView(e.target.value); }}><option value="draft">Черновик{state.draft ? ` · ревизия ${state.draft.revision}` : " · ещё не сохранён"}</option>{state.published.map((v) => <option value={v.label} key={v.label}>Версия {v.label}{v.label === state.active ? " · рабочая" : ""}</option>)}</select></Field>
      {canPublish && <div className="flex flex-wrap gap-2">{view === "draft" && <button className="btn-secondary btn-sm" disabled={!state.draft || dirty || conflict || action.isPending} onClick={() => action.mutate({ suffix: "versions", body: { expected_revision: state.draft!.revision } })}>Опубликовать черновик</button>}{view !== "draft" && view !== state.active && <button className="btn-secondary btn-sm" disabled={action.isPending} onClick={() => action.mutate({ suffix: "activate", body: { version: view, expected_active: state.active } })}>Сделать рабочей</button>}{state.previous && <button className="btn-secondary btn-sm" disabled={action.isPending} onClick={() => action.mutate({ suffix: "rollback", body: { expected_active: state.active } })}>Вернуть {state.previous}</button>}</div>}</div>
      {definition && <SkillDefinitionForm definition={definition} selected={selected} profileSkill={profileSkill}
        readOnly={!canEdit || view !== "draft" || save.isPending} onChange={update} />}
      {definition && canEdit && view === "draft" && <button className="btn-primary" disabled={(!dirty && !!state.draft) || conflict || save.isPending || !definition.instruction.trim()} onClick={() => save.mutate()}>{save.isPending ? "Сохранение…" : "Сохранить черновик"}</button>}
      {!!(save.error || action.error) && <p className="text-sm text-danger" role="alert">{message(save.error || action.error)}</p>}
    </div>
    {canRun && <SkillRunForm path={path} state={state} dirty={dirty} conflict={conflict} onConflict={onConflict}
      onStarted={(data) => {
        setRunId(data.id);
        qc.setQueryData(["skill-run", slug, data.id], data);
        void history.refetch();
      }} />}
    {profileSkill && <p className="text-sm text-muted">Запуск опубликованной версии доступен во вкладке «Черновик ИИ» карточки личности.</p>}
    {!profileSkill && can("knowledge.read") && <div className="panel space-y-4 p-5"><div className="flex flex-wrap items-center justify-between gap-2"><h3 className="text-lg font-semibold">История запусков</h3><button className="btn-secondary btn-sm" onClick={() => void history.refetch()}>Обновить историю</button></div><EditorLoadState resource="историю запусков" query={history} empty={history.data && !history.data.length ? "Запусков пока нет" : undefined} /><div className="space-y-2">{history.data?.map((r) => <button key={r.id} className="block w-full rounded-ui border border-line p-3 text-left text-sm hover:border-accent/40" onClick={() => setRunId(r.id)}>{r.title} · {new Date(r.created_at).toLocaleString("ru-RU")} · {r.operation ? OPERATION_LABEL[r.operation.state] : ({ queued: "В очереди", running: "Выполняется", done: "Завершено", failed: "Ошибка выполнения" } as Record<string, string>)[r.status] ?? "Состояние уточняется"}<span className="block text-muted">{runCost(r)}</span></button>)}</div>{history.data && (historyOffset > 0 || history.data.length === 20) && <div className="flex gap-2"><button className="btn-secondary btn-sm" disabled={!historyOffset} onClick={() => setHistoryOffset(Math.max(0, historyOffset - 20))}>Назад</button><button className="btn-secondary btn-sm" disabled={history.data.length < 20} onClick={() => setHistoryOffset(historyOffset + 20)}>Ранее</button></div>}
      {runId && <><EditorLoadState resource="запуск" query={selectedRun} />{selectedRun.data && <RunResult run={selectedRun.data} refresh={() => void selectedRun.refetch()} error={selectedRun.error} />}</>}</div>}
    {dialog}
  </div>;
}

function SkillDefinitionForm({ definition, selected, profileSkill, readOnly, onChange: update }: {
  definition: Definition; selected?: Pick<Version, "input_json_schema" | "output_json_schema">;
  profileSkill: boolean; readOnly: boolean; onChange: (definition: Definition) => void;
}) {
  const inputLimits = [
    ["min_materials", "Минимум материалов", 20],
    ["max_materials", "Максимум материалов", 20],
    ["max_material_chars", profileSkill ? "Длина исходного описания" : "Символов в одном материале", 60000],
    ["max_total_chars", profileSkill ? "Общий предел текста" : "Символов во всех материалах", 60000],
  ] as const;
  const outputLimits = [
    ["max_summary_chars", profileSkill ? "Длина описания раздела" : "Символов в резюме", 4000],
    ["max_items_per_section", profileSkill ? "Число вопросов и противоречий" : "Пунктов в разделе", 40],
  ] as const;
  const required = definition.output_schema.required_sections;
  return <>
    <Field label="Инструкция для навыка" htmlFor="skill-instruction">
      <textarea id="skill-instruction" className="input min-h-48" maxLength={12000} value={definition.instruction}
        readOnly={readOnly} onChange={(e) => update({ ...definition, instruction: e.target.value })} />
    </Field>
    <details>
      <summary className="disclosure text-sm font-medium">Расширенные настройки</summary>
      <div className="mt-4 grid gap-3 sm:grid-cols-2">
        {(profileSkill ? inputLimits.slice(2) : inputLimits).map(([key, label, max]) => (
          <Field label={label} htmlFor={key} key={key}>
            <input id={key} className="input" type="number" min={1} max={max} disabled={readOnly} value={definition.input_schema[key]}
              onChange={(e) => update({ ...definition, input_schema: { ...definition.input_schema, [key]: Number(e.target.value) } })} />
          </Field>
        ))}
        {outputLimits.map(([key, label, max]) => (
          <Field label={label} htmlFor={key} key={key}>
            <input id={key} className="input" type="number" min={1} max={max} disabled={readOnly} value={definition.output_schema[key]}
              onChange={(e) => update({ ...definition, output_schema: { ...definition.output_schema, [key]: Number(e.target.value) } })} />
          </Field>
        ))}
      </div>
      {!profileSkill && <fieldset className="mt-3 space-y-1">
        <legend className="text-sm font-medium">Обязательные разделы результата</legend>
        {sections.map(([key, label]) => (
          <label className="flex items-start gap-2 text-sm" key={key}>
            <input className="mt-0.5" type="checkbox" disabled={readOnly} checked={required.includes(key)} onChange={(e) => {
              const next = e.target.checked ? [...required, key] : required.filter((item) => item !== key);
              update({ ...definition, output_schema: { ...definition.output_schema, required_sections: next } });
            }} />
            {label}
          </label>
        ))}
      </fieldset>}
      {selected && <details className="mt-3">
        <summary className="disclosure text-sm">Схемы сохранённой версии</summary>
        <pre className="whitespace-pre-wrap break-all text-xs">
          {JSON.stringify({ input: selected.input_json_schema, output: selected.output_json_schema }, null, 2)}
        </pre>
      </details>}
    </details>
  </>;
}

function SkillRunForm({ path, state, dirty, conflict, onStarted, onConflict }: {
  path: string; state: Skill; dirty: boolean; conflict: boolean;
  onStarted: (run: Run) => void; onConflict: (error: unknown) => void;
}) {
  const { me } = useAuth();
  const [title, setTitle] = useState("");
  const [materials, setMaterials] = useState<string[]>([]);
  const [materialPage, setMaterialPage] = useState(1);
  const [mode, setMode] = useState<"draft" | "active">("draft");
  const list = useQuery({
    queryKey: ["skill-materials", materialPage],
    queryFn: ({ signal }) => get<Page<KnowledgeItem>>("/knowledge", { page: materialPage, page_size: 100 }, signal),
  });
  const runPath = `${path}/${mode === "draft" ? "draft/" : ""}runs`;
  const pending = me ? pendingOperationIntent<{ title: string; material_ids: string[]; expected_revision?: number }>(me.id, runPath)?.body : undefined;
  const run = useMutation({
    mutationFn: () => postOperationIntent<Run>(me?.id ?? "", runPath, {
      body: pending ?? {
        title: title.trim(), material_ids: materials,
        ...(mode === "draft" ? { expected_revision: state.draft?.revision } : {}),
      },
    }),
    onSuccess: onStarted,
    onError: onConflict,
  });
  const draftBlocked = mode === "draft" && (!state.draft || dirty || conflict);
  const canStart = !run.isPending && (!!pending || (!!title.trim() && materials.length > 0 && !draftBlocked));
  return <section className="panel space-y-4 p-5">
    <h3 className="text-lg font-semibold">Запустить навык</h3>
    <p className="text-sm text-muted">Результат останется внутренним черновиком. Запуск может быть платным.</p>
    <Field label="Название проверки" htmlFor="skill-run-title">
      <input id="skill-run-title" className="input" maxLength={500} value={pending?.title ?? title}
        disabled={!!pending} onChange={(e) => setTitle(e.target.value)} />
    </Field>
    <Field label="Что запустить" htmlFor="skill-run-mode">
      <select id="skill-run-mode" className="input" value={mode} onChange={(e) => setMode(e.target.value as "draft" | "active")}>
        <option value="draft">Сохранённый черновик</option>
        <option value="active">Рабочая версия {state.active}</option>
      </select>
    </Field>
    <fieldset>
      <legend className="mb-2 text-sm font-medium">Материалы базы знаний</legend>
      <EditorLoadState resource="материалы" query={list} empty={list.data && !list.data.items.length ? "Материалов пока нет" : undefined} />
      <div className="max-h-52 space-y-2 overflow-auto">
        {list.data?.items.map((item) => (
          <label className="flex items-start gap-2 text-sm" key={item.id}>
            <input className="mt-0.5" type="checkbox" disabled={!!pending} checked={(pending?.material_ids ?? materials).includes(item.id)}
              onChange={(e) => setMaterials(e.target.checked ? [...materials, item.id] : materials.filter((id) => id !== item.id))} />
            <span>{item.title}{!item.text_chars && " · нет извлечённого текста"}</span>
          </label>
        ))}
      </div>
      {list.data && <Pagination page={materialPage} pageSize={100} total={list.data.total} onChange={setMaterialPage} />}
    </fieldset>
    {dirty && mode === "draft" && <p className="text-sm text-warning">Сначала сохраните изменения черновика.</p>}
    <button className="btn-primary" disabled={!canStart} onClick={() => run.mutate()}>
      {pending ? "Повторить отправку запроса" : "Запустить"}
    </button>
    {!!run.error && <p className="text-sm text-danger" role="alert">{message(run.error)}</p>}
  </section>;
}

function RunResult({ run, refresh, error }: { run: Run; refresh: () => void; error: unknown }) {
  const result = run.result;
  return <section className="space-y-3 border-t border-line pt-4"><h4 className="font-semibold">{run.title}</h4><p className="text-sm text-muted">Версия: {run.version}{run.draft_revision != null && ` · черновик, ревизия ${run.draft_revision}`}{run.model && ` · модель: ${run.model}`}</p><p className="text-sm text-muted">{runCost(run)}</p>{run.operation && <OperationStatus operation={run.operation} refresh={refresh} readError={error} />}{result && <><p className="text-sm text-muted">Внутренний аналитический черновик. Цитата не подтверждает истинность или полноту утверждения.</p><p>{result.card.summary}</p>{sections.map(([key, label]) => <div key={key}><h5 className="font-semibold">{label}</h5>{result.card[key].length ? <ul className="list-disc space-y-2 pl-5 text-sm">{result.card[key].map((item, i) => <li key={i}>{typeof item === "string" ? item : <>{item.text}{item.reason && <p className="text-muted">{item.reason}</p>}{item.refs?.map((ref, j) => { const source = result.sources.find((s) => s.ref === ref.material); return <p className="text-muted" key={j}>«{ref.quote}» — {source ? <><Link className="underline" to={`/context/knowledge?material=${encodeURIComponent(source.material_id)}`}>{source.title}</Link> <span className="font-mono text-xs">{source.material_id}</span></> : ref.material}</p>; })}</>}</li>)}</ul> : <p className="text-sm text-muted">Нет данных</p>}</div>)}</>}</section>;
}
