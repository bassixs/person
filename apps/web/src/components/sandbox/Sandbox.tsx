import { useMutation, useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { useSearchParams } from "react-router-dom";
import { ApiError, get, IS_DEMO } from "../../api/client";
import { pendingTaskKey, submitSandbox, type SandboxTask, type TaskInputs } from "../../api/taskSandbox";
import type { Page, PersonaListItem, TopicListItem } from "../../api/types";
import { useAuth } from "../../lib/auth";
import { canReadPersonas } from "../../lib/permissions";
import { EditorLoadState } from "../EditorLoadState";
import { OperationStatus, operationBusy, pollOperations } from "../OperationStatus";
import { EmptyState, Field, Pagination } from "../ui";
import { SandboxResult } from "./SandboxResult";

const pageSize = 20;
const initial: TaskInputs = {
  title: "Испытание в песочнице", comment: "", publication: "", attachments: [], topicId: "", personaIds: [],
};

function stored(key: string) {
  try { return sessionStorage.getItem(key); } catch { return null; }
}

function launchError(error: unknown) {
  if (!(error instanceof ApiError)) return "Не удалось подготовить отправку. Проверьте вложения и попробуйте ещё раз.";
  if (error.code === "queue_paused") return "Очередь приостановлена. Испытание не принято, материалы остались в форме.";
  if (error.code === "payment_confirmation_required") return "Исход оплаты предыдущего испытания с этими материалами неизвестен. Для нового запуска сначала нужна сверка в предыдущем испытании.";
  if (error.code === "operation_held") return "Предыдущая операция с этими материалами приостановлена до сверки.";
  if (error.code === "ingestion_busy") return "Сервис сейчас обрабатывает другие вложения. Попробуйте позже.";
  if (error.status === 413) return "Общий размер вложений превышает 20 МБ.";
  if (error.status === 415) return "Формат одного из вложений не поддерживается. Замените файл.";
  if (error.status === 401 || error.status === 403) return "Нет доступа к запуску. Проверьте, что сессия активна и у вас есть разрешение.";
  if (error.status === 404 || error.code === "persona_passport_changed") return "Тема или паспорт больше недоступны. Проверьте выбор.";
  if (error.code === "idempotency_conflict") return "Сервер уже связал ключ с другими материалами. Новый запуск заблокирован до сверки.";
  if (["local_intent_unresolved", "intent_storage_unavailable"].includes(error.code)) return error.message;
  if (error.status === 0 || error.status === 408 || error.status >= 500) return "Сервер не подтвердил приём. Повторите отправку с теми же материалами и выбором. Будет использован тот же ключ.";
  return "Проверьте название, длину текстов, вложения и выбранные материалы.";
}

export function Sandbox() {
  const { me } = useAuth();
  if (IS_DEMO) return <EmptyState title="Песочница доступна на рабочем сервере">Для испытания нужны утверждённые версии и фоновая обработка.</EmptyState>;
  return me ? <SandboxSession key={me.id} actor={me.id} /> : null;
}

function SandboxSession({ actor }: { actor: string }) {
  const [params, setParams] = useSearchParams();
  const lastKey = "lichnosti:sandbox-last:" + actor;
  const [last, setLast] = useState(() => stored(lastKey));
  const id = params.get("trial") ?? last;
  const [editing, setEditing] = useState(false);
  const [input, setInput] = useState(initial);
  const [topicName, setTopicName] = useState("");
  const [attachmentError, setAttachmentError] = useState("");
  const [pendingSnapshot, setPendingSnapshot] = useState<TaskInputs | null>(null);
  const submissionLock = useRef(false);
  const formHeading = useRef<HTMLHeadingElement>(null);
  const filesInput = useRef<HTMLInputElement>(null);
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const hasPending = !!stored(pendingTaskKey(actor));
  const task = useQuery({
    queryKey: ["sandbox-trial", actor, id],
    queryFn: ({ signal }) => get<SandboxTask>("/tasks/" + encodeURIComponent(id!), undefined, signal),
    enabled: !!id,
    staleTime: 0,
    retry: false,
    refetchOnMount: "always",
    refetchOnWindowFocus: "always",
    refetchOnReconnect: "always",
    refetchInterval: (q) => pollOperations(operationBusy(q.state.data), q.state.error),
  });
  const start = useMutation({
    mutationFn: (snapshot: TaskInputs) => submitSandbox(actor, snapshot),
    retry: false,
    onSuccess: ({ id: accepted }) => {
      try {
        sessionStorage.setItem(lastKey, accepted);
        sessionStorage.removeItem(pendingTaskKey(actor));
      } catch { /* The URL still keeps the accepted task ID. */ }
      if (!mounted.current) return;
      setLast(accepted);
      setPendingSnapshot(null);
      setEditing(false);
      setParams((previous) => {
        const next = new URLSearchParams(previous);
        next.set("trial", accepted);
        return next;
      }, { replace: true });
    },
    onError: () => { if (!stored(pendingTaskKey(actor))) setPendingSnapshot(null); },
    onSettled: () => { submissionLock.current = false; },
  });
  const row = task.isFetchedAfterMount && !task.error ? task.data : undefined;
  const canStartAgain = row?.operation.state === "done" || row?.operation.state === "failed"
    || row?.operation.reason_code === "task_result_unrecoverable";
  const canLeaveMissing = task.error instanceof ApiError && task.error.status === 404;
  const showForm = !id || editing || hasPending;
  const ready = !!input.title.trim() && !!(input.comment.trim() || input.publication.trim() || input.attachments.length);
  const locked = start.isPending || !!pendingSnapshot;
  const rejectedForReview = start.error instanceof ApiError
    && ["payment_confirmation_required", "operation_held", "idempotency_conflict"].includes(start.error.code);

  function submit(event: FormEvent) {
    event.preventDefault();
    if (submissionLock.current || !ready || attachmentError || rejectedForReview || (id && !canStartAgain && !canLeaveMissing && !hasPending)) return;
    submissionLock.current = true;
    const snapshot = pendingSnapshot ?? input;
    setPendingSnapshot(snapshot);
    start.mutate(snapshot);
  }

  function edit(topic?: { id: string; title: string }) {
    start.reset();
    if (topic) {
      setInput((value) => ({ ...value, topicId: topic.id }));
      setTopicName(topic.title);
    }
    setEditing(true);
    requestAnimationFrame(() => formHeading.current?.focus());
  }

  return <section className="space-y-5" aria-labelledby="sandbox-title">
    <div>
      <h2 id="sandbox-title" className="text-xl font-semibold text-fg">Песочница</h2>
      <p className="mt-2 max-w-3xl text-sm text-muted">Испытайте ИИ-ядро на материале: проверьте подбор контекста, сравните перспективы и оцените черновики разъяснений.</p>
    </div>

    {showForm && <form className="panel space-y-5 p-4 sm:p-6" onSubmit={submit}>
      <h3 ref={formHeading} tabIndex={-1} className="text-base font-semibold">Входные материалы</h3>
      <fieldset disabled={locked} className="min-w-0 space-y-4">
        <Field label="Название испытания" htmlFor="sandbox-name">
          <input id="sandbox-name" className="input" required maxLength={500} value={input.title} onChange={(e) => setInput({ ...input, title: e.target.value })} />
        </Field>
        <div className="grid gap-4 md:grid-cols-2">
          <Field label="Комментарий" htmlFor="sandbox-comment">
            <textarea id="sandbox-comment" className="input min-h-28" maxLength={40000} value={input.comment} onChange={(e) => setInput({ ...input, comment: e.target.value })} />
          </Field>
          <Field label="Текст публикации" htmlFor="sandbox-publication">
            <textarea id="sandbox-publication" className="input min-h-28" maxLength={40000} value={input.publication} onChange={(e) => setInput({ ...input, publication: e.target.value })} />
          </Field>
        </div>
        <Field label="Дополнительные материалы" hint="До 5 файлов, не более 20 МБ суммарно." htmlFor="sandbox-files">
          <input ref={filesInput} id="sandbox-files" className="input file:mr-2 file:rounded-lg file:border-0 file:bg-elevated file:px-2 file:py-1 file:text-fg" type="file" multiple onChange={(e) => {
            const files = Array.from(e.target.files ?? []);
            const message = files.length > 5 ? "Можно приложить до пяти файлов."
              : files.some((file) => !file.size) ? "Пустой файл нельзя приложить."
              : files.reduce((total, file) => total + file.size, 0) > 20 * 1024 * 1024 ? "Общий размер вложений превышает 20 МБ." : "";
            setAttachmentError(message);
            setInput({ ...input, attachments: message ? [] : files });
          }} />
          {attachmentError && <p role="alert" className="text-sm text-danger">{attachmentError}</p>}
          {input.attachments.length > 1 && <ul className="space-y-1 text-sm text-muted">
            {input.attachments.map((file, index) => <li className="[overflow-wrap:anywhere]" key={index}>{file.name}</li>)}
          </ul>}
          {(input.attachments.length > 0 || attachmentError) && <button className="btn-ghost btn-sm" type="button" onClick={() => {
            if (filesInput.current) filesInput.current.value = "";
            setAttachmentError("");
            setInput({ ...input, attachments: [] });
          }}>Убрать файлы</button>}
        </Field>
        <SandboxSelection actor={actor} input={input} topicName={topicName}
          onTopic={(id, name) => { setInput({ ...input, topicId: id }); setTopicName(name); }}
          onPersonas={(personaIds) => setInput({ ...input, personaIds })} />
      </fieldset>
      {hasPending && !start.isPending && <p className="text-sm text-warning">Приём предыдущего запроса не подтверждён. Если страница была обновлена, заново укажите те же материалы и параметры.</p>}
      <p className="text-sm text-muted">Достаточно одного текста или файла. Запуск может быть платным. Результаты предназначены для внутренней проверки.</p>
      {start.error && <p className="text-sm text-danger" role="alert">{launchError(start.error)}</p>}
      <div className="flex flex-wrap gap-2">
        <button className="btn-primary whitespace-normal" type="submit" disabled={!ready || !!attachmentError || start.isPending || rejectedForReview}>
          {start.isPending ? "Отправляем…" : hasPending ? "Повторить отправку с тем же ключом" : "Запустить испытание"}
        </button>
        {id && !hasPending && <button className="btn-secondary" type="button" disabled={start.isPending} onClick={() => setEditing(false)}>К результатам</button>}
      </div>
    </form>}

    {id && !row && <EditorLoadState resource="испытание" query={{ ...task, isLoading: !task.isFetchedAfterMount }} />}
    {canLeaveMissing && !showForm && <button className="btn-secondary" onClick={() => edit()}>Подготовить новое испытание</button>}
    {row && <div className="space-y-4">
      <section className="panel space-y-2 p-4 sm:p-6">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <h3 className="min-w-0 text-base font-semibold [overflow-wrap:anywhere]">{row.title}</h3>
          {canStartAgain && !showForm && <button className="btn-secondary btn-sm" onClick={() => edit()}>Подготовить новое испытание</button>}
        </div>
        {row.operation.reason_code === "task_result_unrecoverable"
          ? <p className="text-sm text-warning" role="status">Расходы сверены. Полный результат этого испытания недоступен.</p>
          : null}
        <OperationStatus operation={row.operation} refresh={() => void task.refetch()} allowRetry={!hasPending && !start.isPending}
          doneLabel="Обработка завершена" />
        <p className="text-sm text-fg-soft">Подтверждённые расходы: <strong>{row.confirmed_cost_rub.replace(".", ",")} ₽</strong>.</p>
        {row.cost_uncertain && <p className="text-sm text-warning">Часть расходов ещё не подтверждена. Итоговая стоимость неизвестна.</p>}
      </section>
      <SandboxResult task={row} onTopic={canStartAgain && !hasPending ? (topic) => edit({ id: topic.topic_id, title: topic.title }) : undefined} />
    </div>}
  </section>;
}

function SandboxSelection({ actor, input, topicName, onTopic, onPersonas }: {
  actor: string; input: TaskInputs; topicName: string;
  onTopic: (id: string, title: string) => void; onPersonas: (ids: string[]) => void;
}) {
  const { can } = useAuth();
  const [manual, setManual] = useState(false);
  const manualTopic = manual || !!input.topicId;
  const [topicSearch, setTopicSearch] = useState("");
  const [personaSearch, setPersonaSearch] = useState("");
  const [topicPage, setTopicPage] = useState(1);
  const [personaPage, setPersonaPage] = useState(1);
  const [names, setNames] = useState<Record<string, string>>({});
  const topics = useQuery({
    queryKey: ["sandbox-topics", actor, topicSearch, topicPage],
    queryFn: ({ signal }) => get<Page<TopicListItem>>("/topics", { q: topicSearch.trim(), status: ["active", "under_review", "needs_update", "draft"], page: topicPage, page_size: pageSize }, signal),
    enabled: manualTopic,
  });
  const [choosePersonas, setChoosePersonas] = useState(false);
  const personas = useQuery({
    queryKey: ["sandbox-personas", actor, personaSearch, personaPage],
    queryFn: ({ signal }) => get<Page<PersonaListItem>>("/personas", { q: personaSearch.trim(), status: ["active", "pending_approval", "needs_revision", "draft"], page: personaPage, page_size: pageSize }, signal),
    enabled: canReadPersonas(can) && choosePersonas,
  });
  const topicItems = topics.data?.items.filter((item) => item.active_version) ?? [];
  const personaItems = personas.data?.items.filter((item) => item.active_version && item.status !== "archived" && item.status !== "suspended") ?? [];
  return <div className="grid items-start gap-4 md:grid-cols-2">
    <div className="space-y-2 rounded-ui border border-line p-3">
      <Field label="Выбор темы" htmlFor="sandbox-topic-mode">
        <select id="sandbox-topic-mode" className="input" value={manualTopic ? "manual" : "auto"} onChange={(e) => {
          setManual(e.target.value === "manual");
          onTopic("", "");
        }}>
          <option value="auto">Автоматически</option>
          <option value="manual">Из утверждённых тем</option>
        </select>
      </Field>
      {manualTopic && <>
        {input.topicId && <p className="text-sm text-fg-soft">Выбрана тема: <strong>{topicName}</strong></p>}
        <Field label="Поиск темы" htmlFor="sandbox-topic-search">
          <input id="sandbox-topic-search" className="input" maxLength={200} value={topicSearch} onChange={(e) => { setTopicSearch(e.target.value); setTopicPage(1); }} />
        </Field>
        <EditorLoadState resource="утверждённые темы" query={topics} empty={topics.data && !topicItems.length ? "На этой странице нет утверждённых тем" : undefined} />
        <Field label="Утверждённая тема" htmlFor="sandbox-topic">
          <select id="sandbox-topic" className="input" value={input.topicId} required onChange={(e) => {
            const item = topicItems.find((topic) => topic.id === e.target.value);
            onTopic(e.target.value, item?.title ?? "");
          }}>
            <option value="">Выберите тему</option>
            {input.topicId && !topicItems.some((item) => item.id === input.topicId) && <option value={input.topicId}>{topicName}</option>}
            {topicItems.map((item) => <option value={item.id} key={item.id}>{item.title}</option>)}
          </select>
        </Field>
        {topics.data && <Pagination page={topicPage} pageSize={pageSize} total={topics.data.total} onChange={setTopicPage} />}
      </>}
    </div>
    {canReadPersonas(can) && <details className="rounded-ui border border-line px-3" onToggle={(e) => setChoosePersonas(e.currentTarget.open)}>
      <summary className="disclosure text-sm font-semibold">Аналитические персоны · {input.personaIds.length} из 3</summary>
      <div className="space-y-3 pb-3">
        <p className="text-sm text-muted">Необязательно. Выбирайте в нужном порядке. Ядро использует утверждённые паспорта.</p>
        {!!input.personaIds.length && <ol className="list-decimal space-y-1 pl-5 text-sm">
          {input.personaIds.map((id) => <li key={id}>
            <span className="[overflow-wrap:anywhere]">{names[id] ?? "Выбранная персона"}</span>{" "}
            <button type="button" className="btn-ghost btn-sm" onClick={() => onPersonas(input.personaIds.filter((value) => value !== id))}>Убрать</button>
          </li>)}
        </ol>}
        <Field label="Поиск персоны" htmlFor="sandbox-persona-search">
          <input id="sandbox-persona-search" className="input" maxLength={200} value={personaSearch} onChange={(e) => { setPersonaSearch(e.target.value); setPersonaPage(1); }} />
        </Field>
        <EditorLoadState resource="утверждённые персоны" query={personas} empty={personas.data && !personaItems.length ? "На этой странице нет утверждённых персон" : undefined} />
        <ul className="max-h-60 space-y-1 overflow-y-auto">
          {personaItems.map((item) => {
            const selected = input.personaIds.includes(item.id);
            return <li key={item.id}><label className="flex min-h-9 items-start gap-2 py-1 text-sm">
              <input type="checkbox" className="mt-1 shrink-0" checked={selected} disabled={!selected && input.personaIds.length >= 3}
                onChange={() => {
                  setNames((previous) => ({ ...previous, [item.id]: item.display_name }));
                  onPersonas(selected ? input.personaIds.filter((id) => id !== item.id) : [...input.personaIds, item.id]);
                }} />
              <span className="[overflow-wrap:anywhere]">{item.display_name} <span className="text-muted">· v{item.active_version?.label}</span></span>
            </label></li>;
          })}
        </ul>
        {personas.data && <Pagination page={personaPage} pageSize={pageSize} total={personas.data.total} onChange={setPersonaPage} />}
      </div>
    </details>}
  </div>;
}
