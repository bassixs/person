import { AccessDenied } from "../components/AccessDenied";
import { canReadPersonas } from "../lib/permissions";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import clsx from "clsx";
import { Archive, ArchiveRestore, LayoutGrid, List, Plus, Search, Sparkles, Users } from "lucide-react";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { ApiError, get, IS_DEMO, post, postOperationIntent } from "../api/client";
import type { Page, PersonaDetail, PersonaListItem, PersonaStatus } from "../api/types";
import type { ProfileRun, StartBody } from "../components/persona/Profile";
import { useAmbient } from "../components/Ambient";
import { PersonaGameCard } from "../components/PersonaGameCard";
import { EmptyState, ErrorState, Field, Modal, PageHeader, Pagination, PersonaAvatar, Spinner, StatusBadge } from "../components/ui";
import { useAuth } from "../lib/auth";
import { fmtDate, STATUS_LABEL } from "../lib/format";

type Scope = "catalog" | "pending" | "archive";
const SCOPES: { key: Scope; label: string }[] = [
  { key: "catalog", label: "Каталог" },
  { key: "pending", label: "Ожидают проверки" },
  { key: "archive", label: "Архив" },
];
const FILTERABLE: PersonaStatus[] = ["draft", "needs_revision", "pending_approval", "active", "suspended"];

function readView(): "cards" | "table" {
  try {
    return localStorage.getItem("personas.view") === "table" ? "table" : "cards";
  } catch {
    return "cards";
  }
}

function useDebounced<T>(value: T, ms = 250) {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setV(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return v;
}

function VersionLabel({ p }: { p: PersonaListItem }) {
  return (
    <span className="font-mono text-xs text-muted">
      {p.active_version ? `v${p.active_version.label}` : ""}
      {p.active_version && p.draft_version ? " · " : ""}
      {p.draft_version ? `черновик v${p.draft_version.label}` : ""}
    </span>
  );
}

function Completeness({ p }: { p: PersonaListItem }) {
  if (!p.completeness) return null;
  const { fields_filled: f, fields_total: t } = p.completeness;
  return (
    <div className="flex items-center gap-2" title="Поля с определённым или гипотетическим значением">
      <div className="h-1 w-20 overflow-hidden rounded-full bg-line" aria-hidden>
        <div className="h-full rounded-full bg-accent/80" style={{ width: `${(f / t) * 100}%` }} />
      </div>
      <span className="font-mono text-[11px] text-muted">
        {f}/{t}
      </span>
    </div>
  );
}

function ArchiveButton({ p }: { p: PersonaListItem }) {
  const qc = useQueryClient();
  const archived = p.status === "archived";
  const m = useMutation({
    mutationFn: () => post(`/personas/${p.id}/${archived ? "unarchive" : "archive"}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["personas"] }),
  });
  return (
    <button
      className="btn-ghost btn-sm"
      onClick={(e) => {
        e.preventDefault();
        if (archived || window.confirm(`Отправить «${p.display_name}» в архив? Действие обратимо.`)) m.mutate();
      }}
      disabled={m.isPending}
      aria-label={archived ? "Вернуть из архива" : "В архив"}
      title={archived ? "Вернуть из архива" : "В архив"}
    >
      {archived ? <ArchiveRestore className="h-4 w-4" /> : <Archive className="h-4 w-4" />}
    </button>
  );
}

function CreateDialog({ open, onOpenChange }: { open: boolean; onOpenChange: (v: boolean) => void }) {
  const nav = useNavigate();
  const qc = useQueryClient();
  const { me } = useAuth();
  const [mode, setMode] = useState<"manual" | "legend">(IS_DEMO ? "manual" : "legend");
  const [name, setName] = useState("");
  const [ctx, setCtx] = useState("");
  const [legend, setLegend] = useState("");
  const lock = useRef(false);
  const fromDescription = mode === "legend";
  const prepare = fromDescription && !IS_DEMO;
  const m = useMutation({
    mutationFn: async () => {
      const persona = await post<PersonaDetail>("/personas", {
        display_name: name.trim(), short_context: ctx, mode,
        legend_text: fromDescription ? legend : undefined,
      });
      if (!prepare) return { persona };
      const draft = persona.draft_version;
      if (!draft || !me?.id) return { persona, failed: true };
      try {
        const body: StartBody = { version_id: draft.id, expected_revision: draft.revision, mode: "complete" };
        const run = await postOperationIntent<ProfileRun>(me.id, "/personas/" + persona.id + "/profile-runs", { body });
        if (!run?.id) return { persona, failed: true };
        qc.setQueryData(["profile-run", persona.id, run.id], run);
        return { persona, run };
      } catch {
        return { persona, failed: true };
      }
    },
    retry: false,
    onSettled: () => { lock.current = false; },
    onSuccess: ({ persona, run, failed }) => {
      void qc.invalidateQueries({ queryKey: ["personas"] });
      void qc.invalidateQueries({ queryKey: ["overview"] });
      onOpenChange(false);
      nav("/personas/" + persona.id + (run ? "?profileRun=" + encodeURIComponent(run.id) : failed ? "?prepare=failed" : ""));
    },
  });
  const ready = !!name.trim() && (!fromDescription || !!legend.trim());
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!ready || lock.current) return;
    lock.current = true;
    m.mutate();
  };

  return <Modal open={open} onOpenChange={(value) => { if (!lock.current) onOpenChange(value); }}
    title="Новая личность" description="Создайте черновик вымышленной аналитической персоны." wide>
    <form onSubmit={submit} className="space-y-4">
      <fieldset disabled={m.isPending} className="min-w-0 space-y-4">
        <fieldset className="flex flex-wrap gap-3">
          <legend className="mb-2 text-sm font-medium">Способ создания</legend>
          <label className="flex min-h-9 items-center gap-2 text-sm">
            <input type="radio" name="creation-mode" checked={fromDescription} onChange={() => setMode("legend")} />
            {IS_DEMO ? "Из легенды" : "Из свободного описания"}
          </label>
          <label className="flex min-h-9 items-center gap-2 text-sm">
            <input type="radio" name="creation-mode" checked={!fromDescription} onChange={() => setMode("manual")} />
            Вручную
          </label>
        </fieldset>
        <Field label="Имя вымышленной персоны" htmlFor="pn">
          <input id="pn" className="input" value={name} onChange={(e) => setName(e.target.value)} required maxLength={200} autoFocus />
        </Field>
        {fromDescription && <Field label={IS_DEMO ? "Исходная легенда" : "Свободное описание"} htmlFor="pl"
          hint="Описание сохранится как исходный материал. Предложения можно просмотреть перед применением.">
          <textarea id="pl" className="input min-h-36" value={legend} onChange={(e) => setLegend(e.target.value)} required maxLength={20000} />
        </Field>}
        <details>
          <summary className="disclosure text-sm font-medium">Краткий контекст для каталога</summary>
          <Field label="Краткий контекст" htmlFor="pc">
            <input id="pc" className="input" value={ctx} onChange={(e) => setCtx(e.target.value)} maxLength={2000} />
          </Field>
        </details>
      </fieldset>
      {prepare && <p className="text-sm text-muted">Формирование цельного профиля и девяти разделов может быть платным.</p>}
      {m.error && <p className="text-sm text-danger" role="alert">{m.error instanceof ApiError && m.error.status < 500 && m.error.status > 0
        ? m.error.message : "Не удалось подтвердить создание. Проверьте каталог перед повтором."}</p>}
      <div className="flex flex-wrap justify-end gap-2">
        <button type="button" className="btn-ghost" disabled={m.isPending} onClick={() => onOpenChange(false)}>Отмена</button>
        <button type="submit" className="btn-primary whitespace-normal" disabled={!ready || m.isPending}>
          {prepare && <Sparkles className="h-4 w-4 shrink-0" aria-hidden />}
          {m.isPending ? "Сохраняем карточку…" : prepare ? "Создать и сформировать профиль" : "Создать черновик"}
        </button>
      </div>
    </form>
  </Modal>;
}

export function PersonasPage() {
  useAmbient("low");
  const { can } = useAuth();
  const [params, setParams] = useSearchParams();
  const [q, setQ] = useState(params.get("q") ?? "");
  const dq = useDebounced(q);
  const readAll = can("persona.read_all");
  const readPersonas = canReadPersonas(can);
  const scope = (params.get("scope") as Scope) || "catalog";
  const allowed = readPersonas && (readAll || scope === "catalog");
  const statusFilter = readAll ? params.getAll("status") as PersonaStatus[] : [];
  const sort = params.get("sort") ?? "updated_desc";
  const [view, setView] = useState<"cards" | "table">(readView);
  const [page, setPage] = useState(1);
  const statusKey = statusFilter.join(",");
  useEffect(() => { setPage(1); }, [dq, scope, sort, statusKey]);
  const [createOpen, setCreateOpen] = useState(params.get("new") === "1" && can("persona.create"));

  // Синхронизация с URL (например, переход из глобального поиска), не мешая набору текста.
  useEffect(() => {
    const fromUrl = params.get("q") ?? "";
    if (fromUrl !== dq) setQ(fromUrl);
  }, [params]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    const next = new URLSearchParams(params);
    if (dq) next.set("q", dq);
    else next.delete("q");
    if (next.toString() !== params.toString()) setParams(next, { replace: true });
  }, [dq]); // eslint-disable-line react-hooks/exhaustive-deps

  const effectiveStatus =
    scope === "archive" ? ["archived"] : scope === "pending" ? ["pending_approval"] : statusFilter.length ? statusFilter : undefined;

  const list = useQuery({
    queryKey: ["personas", "list", dq, scope, statusFilter.join(","), sort, page],
    queryFn: ({ signal }) => get<Page<PersonaListItem>>("/personas", { q: dq, status: effectiveStatus, sort, page, page_size: 50 }, signal),
    enabled: allowed,
    placeholderData: (prev) => prev,
  });

  const setParam = (k: string, v: string | string[] | null) => {
    const next = new URLSearchParams(params);
    next.delete(k);
    if (Array.isArray(v)) v.forEach((x) => next.append(k, x));
    else if (v) next.set(k, v);
    setParams(next, { replace: true });
  };
  const toggleStatus = (s: PersonaStatus) =>
    setParam("status", statusFilter.includes(s) ? statusFilter.filter((x) => x !== s) : [...statusFilter, s]);
  const switchView = (v: "cards" | "table") => {
    setView(v);
    try {
      localStorage.setItem("personas.view", v);
    } catch {
      /* хранилище недоступно — вид не запоминается */
    }
  };

  if (!allowed) return <div className="shell"><AccessDenied /></div>;

  const items = list.data?.items ?? [];

  return (
    <div className="shell">
      <PageHeader
        eyebrow="Личности"
        title="Аналитические персоны"
        description="Вымышленные внутренние модели. Каждая проходит цикл: легенда → паспорт → интервью → проверки → активация редактором."
        actions={
          can("persona.create") && (
            <button className="btn-primary" onClick={() => setCreateOpen(true)}>
              <Plus className="h-4 w-4" /> Создать личность
            </button>
          )
        }
      />

      <nav className="mb-5 flex gap-1 border-b border-line" aria-label="Подразделы личностей">
        {SCOPES.filter((s) => readAll || s.key === "catalog").map((s) => (
          <button
            key={s.key}
            onClick={() => setParam("scope", s.key === "catalog" ? null : s.key)}
            aria-current={scope === s.key ? "page" : undefined}
            className={clsx("relative px-3 pb-2.5 pt-1 text-sm font-medium", scope === s.key ? "text-fg" : "text-muted hover:text-fg-soft")}
          >
            {s.label}
            {scope === s.key && <span className="absolute inset-x-2 -bottom-px h-0.5 rounded-full bg-accent" />}
          </button>
        ))}
      </nav>

      <div className="mb-5 flex flex-col gap-3 lg:flex-row lg:items-center">
        <div className="relative lg:w-80">
          <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted" aria-hidden />
          <input className="input pl-9" placeholder="Имя или контекст…" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Поиск по каталогу" />
        </div>
        {readAll && scope === "catalog" && (
          <div className="flex flex-wrap gap-1.5" role="group" aria-label="Фильтр по статусу">
            {FILTERABLE.map((s) => (
              <button
                key={s}
                onClick={() => toggleStatus(s)}
                aria-pressed={statusFilter.includes(s)}
                className={clsx(
                  "chip transition-colors",
                  statusFilter.includes(s) ? "border-accent/60 bg-accent/10 text-fg" : "text-muted hover:text-fg-soft",
                )}
              >
                {STATUS_LABEL[s]}
              </button>
            ))}
          </div>
        )}
        <div className="flex items-center gap-2 lg:ml-auto">
          <select className="input h-9 w-auto py-1" value={sort} onChange={(e) => setParam("sort", e.target.value)} aria-label="Сортировка">
            <option value="updated_desc">Недавно изменённые</option>
            <option value="created_desc">Недавно созданные</option>
            <option value="name_asc">По имени</option>
          </select>
          <div className="flex rounded-ui border border-line-strong p-0.5" role="group" aria-label="Вид">
            <button className={clsx("btn-sm btn px-2", view === "cards" ? "bg-elevated text-fg" : "text-muted")} onClick={() => switchView("cards")} aria-pressed={view === "cards"} aria-label="Карточки">
              <LayoutGrid className="h-4 w-4" />
            </button>
            <button className={clsx("btn-sm btn px-2", view === "table" ? "bg-elevated text-fg" : "text-muted")} onClick={() => switchView("table")} aria-pressed={view === "table"} aria-label="Таблица">
              <List className="h-4 w-4" />
            </button>
          </div>
        </div>
      </div>

      {list.isLoading && (
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
          {[0, 1, 2].map((i) => (
            <div key={i} className="skeleton h-40" />
          ))}
        </div>
      )}
      {list.error && <ErrorState error={list.error} onRetry={() => list.refetch()} />}

      {list.data && items.length === 0 && (
        <EmptyState
          icon={<Users className="h-8 w-8" />}
          title={dq || statusFilter.length ? "Ничего не найдено" : scope === "archive" ? "Архив пуст" : scope === "pending" ? "Нет персон на согласовании" : "Пока нет ни одной личности"}
          action={
            !dq && scope === "catalog" && can("persona.create") ? (
              <button className="btn-primary" onClick={() => setCreateOpen(true)}>
                <Plus className="h-4 w-4" /> Создать первую
              </button>
            ) : undefined
          }
        >
          {dq || statusFilter.length
            ? "Измените запрос или сбросьте фильтры."
            : scope === "catalog"
              ? can("persona.read_all")
                ? "Создайте личность вручную или из краткой легенды. Семь исходных легенд можно импортировать как черновики командой seed-personas."
                : "Утверждённых персон пока нет."
              : null}
        </EmptyState>
      )}

      {items.length > 0 && (
        <p className="mb-3 font-mono text-xs text-muted" aria-live="polite">
          Найдено: {list.data?.total}
        </p>
      )}

      {items.length > 0 && view === "cards" && (
        <div className="grid grid-cols-[repeat(auto-fill,minmax(160px,1fr))] gap-4 sm:grid-cols-[repeat(auto-fill,minmax(220px,1fr))] sm:gap-5">
          {items.map((p, i) => (
            <PersonaGameCard
              key={p.id}
              p={p}
              index={i}
              total={items.length}
              action={can("persona.archive") ? <ArchiveButton p={p} /> : undefined}
            />
          ))}
        </div>
      )}

      {items.length > 0 && view === "table" && (
        <div className="panel overflow-x-auto" tabIndex={0} role="region" aria-label="Таблица: прокрутите вправо для просмотра остальных столбцов">
          <table className="w-full min-w-[760px] text-left text-sm">
            <thead className="border-b border-line">
              <tr className="label-mono">
                <th className="px-4 py-3 font-normal">Имя</th>
                <th className="px-4 py-3 font-normal">Статус</th>
                <th className="px-4 py-3 font-normal">Версия</th>
                <th className="px-4 py-3 font-normal">Заполненность</th>
                <th className="px-4 py-3 font-normal">Замечания</th>
                <th className="px-4 py-3 font-normal">Автор</th>
                <th className="px-4 py-3 font-normal">Изменена</th>
                <th className="px-2 py-3" />
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {items.map((p) => (
                <tr key={p.id} className="transition-colors hover:bg-elevated/50">
                  <td className="px-4 py-2.5">
                    <Link to={`/personas/${p.id}`} className="flex items-center gap-2.5 font-medium text-fg hover:text-accent">
                      <PersonaAvatar name={p.display_name} size={28} />
                      {p.display_name}
                    </Link>
                  </td>
                  <td className="px-4 py-2.5">
                    <StatusBadge status={p.status} />
                  </td>
                  <td className="px-4 py-2.5">
                    <VersionLabel p={p} />
                  </td>
                  <td className="px-4 py-2.5">
                    <Completeness p={p} />
                  </td>
                  <td className="px-4 py-2.5 text-xs text-muted">{p.open_issues === null ? "не проверялась" : p.open_issues}</td>
                  <td className="px-4 py-2.5 text-muted">{p.created_by?.display_name ?? "—"}</td>
                  <td className="px-4 py-2.5 font-mono text-xs text-muted">{fmtDate(p.updated_at)}</td>
                  <td className="px-2 py-2.5">{can("persona.archive") && <ArchiveButton p={p} />}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {list.data && <Pagination page={page} total={list.data.total} pageSize={50} onChange={setPage} />}
      {list.isFetching && !list.isLoading && (
        <div className="fixed bottom-4 right-4 z-30">
          <Spinner label="Обновление…" />
        </div>
      )}

      {can("persona.create") && <CreateDialog open={createOpen} onOpenChange={setCreateOpen} />}
    </div>
  );
}
