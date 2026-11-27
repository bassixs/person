import { useMutation, useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { PlugZap } from "lucide-react";
import { useState } from "react";
import { get, post } from "../api/client";
import type { IntegrationStatus, JobsStatus, OperationState } from "../api/types";
import { useAuth } from "../lib/auth";
import { OPERATION_LABEL, OperationReadError, operationError } from "./OperationStatus";
import { fmtDateTime } from "../lib/format";
import { ErrorState, Spinner } from "./ui";

function Row({ i }: { i: IntegrationStatus }) {
  const { can } = useAuth();
  const [result, setResult] = useState<IntegrationStatus | null>(null);
  const check = useMutation({
    mutationFn: () => post<IntegrationStatus>(`/integrations/${i.name}/check`),
    onSuccess: setResult,
  });
  const checkable = i.name !== "search" && (i.status === "configured" || i.name === "queue") && can("integrations.diagnose");
  const shown = result ?? i;
  const label =
    shown.ok === true
        ? "Подключено и проверено"
        : shown.ok === false
          ? "Ошибка соединения"
          : i.status === "not_configured" ? "Не подключено" : "Настроено, не проверено";
  const tone = shown.ok ? "text-success" : shown.ok === false ? "text-danger" : i.status === "not_configured" ? "text-muted" : "text-warning";
  return (
    <li className="flex flex-col gap-3 py-4 sm:flex-row sm:items-start">
      <div className="min-w-0 flex-1">
        <div className="font-semibold text-fg">{i.title}</div>
        <div className={clsx("mt-0.5 text-sm", tone)}>{label}</div>
        {check.error && <p className="mt-1 text-xs text-danger" role="alert">{operationError(check.error)}</p>}
        {result?.error && <div className="mt-1 font-mono text-xs text-danger">{result.error}</div>}
        {result?.latency_ms !== undefined && <div className="mt-1 font-mono text-xs text-muted">задержка {result.latency_ms} мс</div>}
        <p className="mt-2 text-xs text-muted">{i.how_to_connect}</p>
        {(i.name !== "queue" || can("integrations.diagnose")) && Object.values(shown.detail).some((v) => v !== null && v !== "") && (
          <div className="mt-1 font-mono text-[11px] text-muted">
            {Object.entries(shown.detail)
              .filter(([key, v]) => v !== null && v !== "" && (i.name !== "queue" || ["backend", "long_workers", "service_workers", "maintenance_age_seconds"].includes(key)))
              .map(([k, v]) => `${k}: ${v}`)
              .join(" · ")}
          </div>
        )}
      </div>
      {checkable && (
        <button className="btn-secondary btn-sm" onClick={() => check.mutate()} disabled={check.isPending}>
          <PlugZap className="h-4 w-4" /> {check.isPending ? "Проверка…" : "Проверить соединение"}
        </button>
      )}
    </li>
  );
}

export function IntegrationsList() {
  const q = useQuery({ queryKey: ["integrations"], queryFn: () => get<IntegrationStatus[]>("/integrations/status") });
  const { can } = useAuth();
  const showQueue = can("audit.read") && !!q.data?.some((i) => i.name === "queue");
  const jobs = useQuery({ queryKey: ["jobs", "status"], queryFn: () => get<JobsStatus>("/jobs/status"), enabled: showQueue });
  if (q.isLoading) return <Spinner />;
  if (q.error) return <ErrorState error={q.error} onRetry={() => q.refetch()} />;
  return (
    <div className="panel px-5">
      <ul className="divide-y divide-line">{q.data?.map((i) => <Row key={i.name} i={i} />)}</ul>
      {showQueue && (
        <section className="space-y-2 border-t border-line py-4 text-sm" aria-label="Диагностика очереди">
          <h3 className="font-semibold text-fg">Диагностика очереди</h3>
          {jobs.isLoading && <Spinner />}
          <OperationReadError error={jobs.error} refresh={() => void jobs.refetch()} />
          {jobs.data && (
            <>
              <p>{jobs.data.backend} · {{ closed: "Приём закрыт", open: "Приём открыт", draining: "Завершение начатых операций" }[jobs.data.mode]}</p>
              <dl className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                {(Object.keys(OPERATION_LABEL) as OperationState[]).map((state) => (
                  <div key={state}><dt className="text-muted">{OPERATION_LABEL[state]}</dt><dd>{jobs.data?.counts[state] ?? 0}</dd></div>
                ))}
              </dl>
              <p>Ожидание самой старой операции · {jobs.data.oldest_queued_seconds === null ? "нет наблюдения" : jobs.data.oldest_queued_seconds + " с"}</p>
              <p>Просрочено исполнений · {jobs.data.stale_running}</p>
              <p>Последнее обслуживание · {jobs.data.maintenance_at ? fmtDateTime(jobs.data.maintenance_at) : "нет наблюдения"}</p>
              <button className="btn-secondary btn-sm" onClick={() => void jobs.refetch()} disabled={jobs.isFetching}>Обновить диагностику</button>
            </>
          )}
        </section>
      )}
      <p className="border-t border-line py-3 text-xs text-muted">
        Секреты хранятся только на сервере и не передаются в браузер. «Подключено» показывается лишь после реального
        успешного вызова.
      </p>
    </div>
  );
}
