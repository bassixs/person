import { useMutation, useQuery } from "@tanstack/react-query";
import clsx from "clsx";
import { useEffect, useRef, useState } from "react";
import { ApiError, get, pendingOperationIntent, postOperationIntent } from "../api/client";
import type { OperationKind, OperationRetry, OperationRetryResult, OperationView } from "../api/types";
import { useAuth } from "../lib/auth";
import { fmtDateTime } from "../lib/format";
import { Field, Modal } from "./ui";

export const OPERATION_LABEL = {
  held: "Приостановлено",
  queued: "В очереди",
  running: "Выполняется",
  retry: "Следующая попытка",
  unknown: "Исход оплаты неизвестен",
  done: "Завершено",
  failed: "Ошибка выполнения",
};

type OperationRecord = { operation?: OperationView | null };

export function operationBusy(row?: OperationRecord | null, legacyBusy = false) {
  return row?.operation ? ["queued", "running", "retry"].includes(row.operation.state) : legacyBusy;
}

export function blocksOperationStart(row?: OperationRecord | null) {
  return row?.operation?.state === "unknown" || row?.operation?.state === "held";
}

export function pollOperations(active: boolean, error: unknown): number | false {
  return active && !error ? 4000 : false;
}

export function operationError(error: unknown, sending = false): string {
  if (!(error instanceof ApiError)) return "Операция недоступна. Попробуйте ещё раз.";
  switch (error.code) {
    case "ai_budget_exhausted": return "Лимит расходов исчерпан. Обратитесь к администратору.";
    case "ai_budget_uncertain": return "Есть несверенные расходы. Новый запрос недоступен до уточнения.";
    case "ai_price_unavailable": return "Стоимость запроса не подтверждена. Попробуйте позже.";
    case "ai_budget_not_configured": return "Лимит расходов не настроен. Обратитесь к администратору.";
    case "operation_changed": return "Состояние изменилось. Обновите статус перед новым решением.";
    case "retry_already_authorized": return "Другой сотрудник уже разрешил повтор. Показан принятый запуск.";
    case "payment_confirmation_required": return "Исход оплаты предыдущего запуска неизвестен. Обновите статус операции.";
    case "operation_held": return "Операция приостановлена до отдельного решения.";
    case "idempotency_conflict": return "Ключ уже связан с другим действием. Обновите статус операции.";
    case "intent_key_required": return "Серверу нужен новый ключ запроса. Обновите статус операции.";
    case "queue_paused": return "Приём фоновых операций приостановлен.";
    case "intent_storage_unavailable":
    case "local_intent_unresolved": return error.message;
  }
  if (error.status === 401) return "Сессия завершилась. Войдите снова.";
  if (error.status === 403) return "У вас нет разрешения на это действие.";
  if (error.status === 404) return "Операция недоступна или больше не существует.";
  if (error.status === 0 || error.status === 408 || error.status >= 500) {
    return sending
      ? "Сервис не подтвердил приём. Повторная отправка использует тот же ключ запроса."
      : "Не удалось обновить статус. Повторите чтение.";
  }
  return error.message;
}

export function OperationReadError({ error, refresh }: { error: unknown; refresh: () => void }) {
  if (!error) return null;
  return (
    <div className="my-2 flex flex-wrap items-center gap-2 text-xs text-danger" role="alert">
      {operationError(error)}
      <button type="button" className="btn-ghost btn-sm" onClick={refresh}>Повторить чтение</button>
    </div>
  );
}

const statusPaths: Record<OperationKind, RegExp> = {
  validation: /^\/api\/v1\/personas\/[\w-]+\/validations\/[\w-]+$/,
  lab: /^\/api\/v1\/personas\/[\w-]+\/lab\/runs\/[\w-]+$/,
  understanding: /^\/api\/v1\/topics\/[\w-]+\/understanding\/[\w-]+$/,
  monitor: /^\/api\/v1\/monitoring\/runs\/[\w-]+$/,
  index: /^\/api\/v1\/knowledge\/[\w-]+$/,
  signal: /^\/api\/v1\/personas\/[\w-]+\/consistency$/,
  task_context: /^\/api\/v1\/tasks\/[\w-]+$/,
  skill_card: /^\/api\/v1\/(?:skills\/[\w-]+\/runs|personas\/[\w-]+\/profile-runs)\/[\w-]+$/,
};

function readTarget(value: unknown, kind: OperationKind) {
  if (!value || typeof value !== "object") return null;
  const { operation_id, status_url } = value as Partial<OperationRetryResult>;
  if (typeof operation_id !== "string" || typeof status_url !== "string" || !statusPaths[kind].test(status_url)) return null;
  return { id: operation_id, path: status_url.slice("/api/v1".length) };
}

export function OperationLabel({ operation, doneLabel }: { operation: OperationView; doneLabel?: string }) {
  const tone = operation.state === "failed" ? "text-danger"
    : ["unknown", "retry", "held"].includes(operation.state) ? "text-warning"
    : operation.state === "done" ? "text-success" : "text-muted";
  return (
    <span className={clsx("chip border-line", tone)}>
      {(operation.state === "done" && doneLabel) || OPERATION_LABEL[operation.state] || "Состояние уточняется"}
    </span>
  );
}

export function OperationStatus({
  operation, refresh, readError, allowRetry = true, doneLabel,
}: {
  operation: OperationView;
  refresh: () => void;
  readError?: unknown;
  allowRetry?: boolean;
  doneLabel?: string;
}) {
  return <OperationStatusBody key={operation.id} {...{ operation, refresh, readError, allowRetry, doneLabel }} />;
}

function OperationStatusBody({
  operation, refresh, readError, allowRetry, doneLabel,
}: {
  operation: OperationView;
  refresh: () => void;
  readError?: unknown;
  allowRetry: boolean;
  doneLabel?: string;
}) {
  const { me } = useAuth();
  const actor = me?.id;
  const path = "/jobs/" + operation.id + "/retry";
  const [confirmation, setConfirmation] = useState<{ reason: string; revision: number } | null>(null);
  const [target, setTarget] = useState<ReturnType<typeof readTarget>>(null);
  const [notice, setNotice] = useState("");
  const [changedRevision, setChangedRevision] = useState<number | null>(null);
  const [authorized, setAuthorized] = useState(false);
  const lock = useRef(false);
  const [now, setNow] = useState(Date.now);
  const active = operationBusy({ operation });
  useEffect(() => {
    if (!active || !operation.queued_at) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [active, operation.queued_at]);
  const seconds = operation.queued_at ? Math.max(0, Math.floor((now - Date.parse(operation.queued_at)) / 1000)) : null;
  const age = seconds !== null && Number.isFinite(seconds) ? seconds : null;
  const child = useQuery({
    queryKey: ["operation-child", target?.id, target?.path],
    enabled: !!target && operation.kind !== "task_context",
    queryFn: () => get<OperationRecord>(target!.path),
    refetchInterval: (q) => pollOperations(operationBusy(q.state.data), q.state.error),
  });
  const childOperation = child.data?.operation?.id === target?.id ? child.data?.operation : undefined;
  const retry = useMutation({
    mutationFn: (body: OperationRetry) => postOperationIntent<OperationRetryResult>(actor!, path, { body }),
    onSuccess: (data) => {
      setAuthorized(true);
      setTarget(readTarget(data, operation.kind));
      setConfirmation(null);
      setNotice("Повтор разрешён. Статус принятого запуска обновляется.");
      refresh();
    },
    onError: (error) => {
      if (error instanceof ApiError && error.code === "retry_already_authorized") {
        setAuthorized(true);
        const existing = readTarget(error.details, operation.kind);
        setTarget(existing);
        setNotice(existing ? operationError(error) : "Повтор уже разрешён. Обновите статус операции.");
        setConfirmation(null);
        refresh();
      } else if (error instanceof ApiError && error.code === "operation_changed") {
        setChangedRevision(confirmation?.revision ?? operation.revision);
        setNotice(operationError(error));
        setConfirmation(null);
        refresh();
      }
    },
    onSettled: () => { lock.current = false; },
  });
  const pending = actor ? pendingOperationIntent<OperationRetry>(actor, path)?.body : undefined;
  const available = !!actor && allowRetry && !readError && !authorized && changedRevision !== operation.revision && operation.state === "unknown" && operation.can_authorize_retry;
  const refreshStatus = () => {
    refresh();
    if (target && operation.kind !== "task_context") void child.refetch();
  };

  return (
    <div className="my-2 space-y-2 rounded-ui border border-line bg-canvas/40 p-2.5 text-xs">
      <div className="space-y-1" aria-live="polite">
        <OperationLabel operation={operation} doneLabel={doneLabel} />
        {active && age !== null && (
          <p className="text-muted" aria-live="off">С момента постановки {age < 60 ? age + " с" : Math.floor(age / 60) + " мин"}</p>
        )}
        {active && age !== null && age >= 60 && <p className="text-muted">Операция занимает больше времени. Можно продолжить работу.</p>}
        {operation.state === "retry" && operation.next_attempt_at && (
          <p className="text-muted">Назначена на {fmtDateTime(operation.next_attempt_at)}.</p>
        )}
        {(operation.message || operation.reason_code) && <p className="text-fg-soft">{operation.message ?? operation.reason_code}</p>}
        {operation.state === "unknown" && <p className="text-warning">Предыдущий запрос мог быть оплачен.</p>}
        {notice && (authorized || changedRevision === operation.revision) && <p>{notice}</p>}
        {target && operation.kind !== "task_context" && (
          <div className="space-y-1">
            <p className="text-muted">Повторный запуск</p>
            {childOperation && <OperationLabel operation={childOperation} />}
            {childOperation?.message && <p>{childOperation.message}</p>}
            {child.isLoading && <p>Читаем статус повторного запуска…</p>}
            <OperationReadError error={child.error} refresh={() => void child.refetch()} />
          </div>
        )}
      </div>
      <OperationReadError error={readError} refresh={refreshStatus} />
      <div className="flex flex-wrap gap-2">
        {!readError && <button type="button" className="btn-secondary btn-sm" onClick={refreshStatus}>Обновить статус</button>}
        {available && (
          <button type="button" className="btn-secondary btn-sm" onClick={() => {
            retry.reset();
            setConfirmation({ reason: pending?.reason ?? "", revision: pending?.expected_revision ?? operation.revision });
          }}>
            {pending ? "Повторить отправку подтверждения" : "Подтвердить платный повтор"}
          </button>
        )}
      </div>
      {confirmation && (
        <Modal open onOpenChange={(open) => { if (!open && !lock.current) setConfirmation(null); }}
          title="Подтверждение платного повтора"
          description="Предыдущий запрос мог быть оплачен. Повторный запуск может привести к ещё одному списанию.">
          <form className="space-y-4" onSubmit={(event) => {
            event.preventDefault();
            const reason = confirmation.reason.trim();
            if (!available || lock.current || !reason || reason.length > 500) return;
            lock.current = true;
            retry.mutate({ acknowledge_possible_charge: true, expected_revision: confirmation.revision, reason });
          }}>
            <Field label="Причина повтора" htmlFor={"retry-reason-" + operation.id}>
              <textarea id={"retry-reason-" + operation.id} className="input" required maxLength={500}
                value={confirmation.reason} disabled={retry.isPending || !!pending}
                onChange={(event) => setConfirmation({ ...confirmation, reason: event.target.value })} />
            </Field>
            {retry.error && <p className="text-sm text-danger" role="alert">{operationError(retry.error, true)}</p>}
            <div className="flex flex-wrap justify-end gap-2">
              <button type="button" className="btn-ghost" disabled={retry.isPending} onClick={() => setConfirmation(null)}>Отмена</button>
              <button type="submit" className="btn-primary" disabled={!available || retry.isPending || !confirmation.reason.trim()}>
                {retry.isPending ? "Отправляем…" : "Разрешить повтор с возможной оплатой"}
              </button>
            </div>
          </form>
        </Modal>
      )}
    </div>
  );
}
