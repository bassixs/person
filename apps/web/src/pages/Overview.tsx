import { useQuery } from "@tanstack/react-query";
import { Activity, ArrowRight, BookOpen, ClipboardList, Plug, Radar, UserPlus, Users } from "lucide-react";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { get } from "../api/client";
import type { MonitorOverview, Overview, PersonaListItem, Page, TopicListItem } from "../api/types";
import { useAmbient } from "../components/Ambient";
import { EditorLoadState } from "../components/EditorLoadState";
import { ErrorState, StatusBadge } from "../components/ui";
import { useAuth } from "../lib/auth";
import { canReadPersonas, canReadTopics } from "../lib/permissions";
import { ACTION_LABEL, fmtDateTime } from "../lib/format";

function Stat({ label, value, hint, icon }: { label: string; value: ReactNode; hint?: string; icon: ReactNode }) {
  return (
    <div className="panel p-4" role="group" aria-label={label}>
      <div className="flex items-center justify-between">
        <span className="label-mono">{label}</span>
        <span className="text-muted">{icon}</span>
      </div>
      <div className="mt-3 text-[28px] font-bold leading-none text-fg">{value}</div>
      {hint && <div className="mt-2 text-xs text-muted">{hint}</div>}
    </div>
  );
}

export function OverviewPage() {
  useAmbient("high");
  const { me, can } = useAuth();
  const readPersonas = canReadPersonas(can);
  const readDrafts = can("persona.read_all");
  const readTopics = canReadTopics(can);
  const readMonitoring = can("monitor.read");
  const ov = useQuery({ queryKey: ["overview"], queryFn: () => get<Overview>("/overview") });
  const drafts = useQuery({
    queryKey: ["personas", "attention"],
    queryFn: () => get<Page<PersonaListItem>>("/personas", { status: ["draft", "needs_revision"], page_size: 5 }),
    enabled: readDrafts,
  });

  const topics = useQuery({
    queryKey: ["topics", "overview"],
    queryFn: () => get<Page<TopicListItem>>("/topics", { page_size: 1 }),
    enabled: readTopics,
  });
  const monitoring = useQuery({
    queryKey: ["monitoring", "overview"],
    queryFn: () => get<MonitorOverview>("/monitoring/overview"),
    enabled: readMonitoring,
  });
  const overview = ov.isSuccess ? ov.data : undefined;
  const p = overview?.personas;
  const monitor = monitoring.isSuccess ? monitoring.data : undefined;
  const systemFailure = ov.isError && (!readDrafts || drafts.isError) && (!readTopics || topics.isError) && (!readMonitoring || monitoring.isError);

  return (
    <div className="shell space-y-8">
      <section className="hero-glow relative overflow-hidden rounded-hero border border-line p-6 sm:p-10">
        <div className="label-mono text-accent/90">Рабочее пространство</div>
        <h1 className="mt-3 max-w-3xl text-[26px] font-bold leading-[1.1] text-fg sm:text-[34px]">
          Добрый день, {me?.display_name.split(" ")[0]}.
          <br />
          <span className="text-glow">Сайт настраивает, ИИ предлагает, редактор утверждает.</span>
        </h1>
        <p className="mt-4 max-w-2xl text-[15px] leading-relaxed text-muted">
          Аналитические персоны — вымышленные внутренние модели для поиска вопросов и различий восприятия. Они не
          заменяют реальных людей, источники фактов или опросы.
        </p>
        <div className="mt-6 flex flex-wrap gap-2">
          {can("persona.create") && (
            <Link to="/personas?new=1" className="btn-primary">
              <UserPlus className="h-4 w-4" /> Создать личность
            </Link>
          )}
          {readPersonas && <Link to="/personas" className="btn-secondary">
            Каталог личностей <ArrowRight className="h-4 w-4" />
          </Link>}
          {readTopics && <Link to="/context" className="btn-secondary">
            Контекст
          </Link>}
          <Link to="/tasks" className="btn-secondary">
            Задания
          </Link>
        </div>
      </section>

      {systemFailure ? <ErrorState title="Не удалось загрузить обзор" error={ov.error} onRetry={() => {
        void ov.refetch();
        if (readDrafts) void drafts.refetch();
        if (readTopics) void topics.refetch();
        if (readMonitoring) void monitoring.refetch();
      }} /> : <EditorLoadState resource="сводку системы" query={ov} empty={overview ? undefined : "Сводка пока недоступна"} />}
      <section aria-label="Показатели" className="grid grid-cols-2 gap-3 lg:grid-cols-4 xl:grid-cols-6">
        {readPersonas && p && (
          <Stat label="Персоны с активной версией" value={p.with_active_version} icon={<Users className="h-4 w-4" />} />
        )}
        {readDrafts && p && (
          <>
            <Stat label="Черновики" value={(p.by_status.draft ?? 0) + (p.by_status.needs_revision ?? 0)} icon={<BookOpen className="h-4 w-4" />} />
            <Stat label="На согласовании" value={p.by_status.pending_approval ?? 0} icon={<ClipboardList className="h-4 w-4" />} />
          </>
        )}
        {readTopics && !systemFailure && (
          topics.isSuccess && topics.data ? (
            <Stat label="Темы" value={topics.data.total} hint={topics.data.total ? "доступно в каталоге" : "Каталог тем пока пуст"} icon={<BookOpen className="h-4 w-4" />} />
          ) : (
            <div className="col-span-2"><EditorLoadState resource="темы" query={topics} empty="Сводка тем недоступна" /></div>
          )
        )}
        <Stat label="Задания" value={<span className="text-sm">В разработке</span>} hint="Итерация 5" icon={<ClipboardList className="h-4 w-4" />} />
        {readMonitoring && !systemFailure && (
          monitor ? (
            <Stat
              label="Мониторинг"
              value={monitor.topics.length}
              hint={(monitor.topics.length ? "тем с включённым мониторингом" : "Расписание тем пока не настроено")
                + (monitor.pending_findings ? ' · Находок на разборе: ' + monitor.pending_findings : "")}
              icon={<Radar className="h-4 w-4" />}
            />
          ) : (
            <div className="col-span-2"><EditorLoadState resource="мониторинг" query={monitoring} empty="Сводка мониторинга недоступна" /></div>
          )
        )}
      </section>

      {!systemFailure && (readDrafts || overview) && (
        <div className="grid gap-6 lg:grid-cols-3">
          {readDrafts && (
            <section className="panel p-5 lg:col-span-2" aria-labelledby="attn">
              <h2 id="attn" className="text-base font-semibold text-fg">Требует внимания</h2>
              <p className="mt-1 text-sm text-muted">Черновики паспортов, ожидающие доработки.</p>
              <div className="mt-4 divide-y divide-line">
                <EditorLoadState resource="черновики паспортов" query={drafts} />
                {drafts.isSuccess && drafts.data?.items.map((d) => (
                  <Link key={d.id} to={'/personas/' + d.id} className="flex items-center gap-3 py-3 transition-colors hover:text-fg">
                    <div className="min-w-0 flex-1">
                      <div className="truncate font-medium text-fg-soft">{d.display_name}</div>
                      {d.completeness && (
                        <div className="truncate text-xs text-muted">
                          Заполнено {d.completeness.fields_filled} из {d.completeness.fields_total} полей
                        </div>
                      )}
                    </div>
                    <StatusBadge status={d.status} />
                  </Link>
                ))}
                {drafts.isSuccess && !drafts.data?.items.length && <p className="py-6 text-sm text-muted">Черновиков пока нет.</p>}
              </div>
            </section>
          )}

          {overview && (
            <section className="panel p-5 lg:col-start-3" aria-labelledby="integr">
              <h2 id="integr" className="flex items-center gap-2 text-base font-semibold text-fg">
                <Plug className="h-4 w-4 text-muted" /> Подключения
              </h2>
              <ul className="mt-4 space-y-3">
                {overview.integrations.map((i) => (
                  <li key={i.name} className="flex flex-wrap items-start justify-between gap-x-3 gap-y-1 text-sm">
                    <span className="text-fg-soft">{i.title}</span>
                    <span className={i.status === "configured" ? "text-warning" : "text-muted"}>
                      {i.status === "configured" ? "настроен, не проверен" : "не подключён"}
                    </span>
                    {i.name === "max" && <span className="text-muted">Работа с заданиями в разработке</span>}
                  </li>
                ))}
              </ul>
              <p className="mt-4 text-xs text-muted">
                Без подключения ИИ-функции честно недоступны — система не показывает выдуманных результатов.
              </p>
            </section>
          )}
        </div>
      )}

      {!!overview?.recent_events.length && (
      <section className="panel p-5" aria-labelledby="events">
        <h2 id="events" className="flex items-center gap-2 text-base font-semibold text-fg">
          <Activity className="h-4 w-4 text-muted" /> Последние события
        </h2>
        <ul className="mt-3 divide-y divide-line text-sm">
          {overview.recent_events.map((e) => (
            <li key={e.id} className="flex flex-wrap items-baseline gap-x-2 py-2.5">
              <span className="font-medium text-fg-soft">{e.actor?.display_name ?? "Система"}</span>
              <span className="text-muted">{ACTION_LABEL[e.action] ?? "Действие сотрудника"}</span>
              {e.entity_version && <span className="font-mono text-xs text-muted">v{e.entity_version}</span>}
              <span className="ml-auto font-mono text-xs text-muted">{fmtDateTime(e.occurred_at)}</span>
            </li>
          ))}
        </ul>
      </section>
      )}
    </div>
  );
}
