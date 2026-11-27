import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ApiError, postOperationIntent, setCsrfToken } from "../api/client";
import type { OperationState, OperationView } from "../api/types";
import { IntegrationsList } from "./Integrations";
import { OPERATION_LABEL, OperationStatus, operationBusy, pollOperations } from "./OperationStatus";

const identity = vi.hoisted(() => ({ actor: "editor-a", permissions: new Set<string>() }));
vi.mock("../lib/auth", () => ({
  useAuth: () => ({ me: { id: identity.actor }, can: (permission: string) => identity.permissions.has(permission) }),
}));

const child = {
  operation_id: "child-1", parent_id: "parent-1", kind: "validation", domain_id: "run-2",
  status_url: "/api/v1/personas/persona-1/validations/run-2",
};
const fixture = (state: OperationState, extra: Partial<OperationView> = {}): OperationView => ({
  id: "parent-1", parent_id: null, kind: "validation", state, revision: 3,
  queued_at: new Date(Date.now() - 125_000).toISOString(), next_attempt_at: null,
  attempt: 1, max_attempts: 3, reason_code: null, message: null, can_authorize_retry: false, ...extra,
});
const authorized = () => fixture("unknown", {
  can_authorize_retry: true, reason_code: "payment_outcome_unknown", message: "Ответ провайдера потерян.",
});
const fetchMock = vi.fn<typeof fetch>();
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const apiError = (code: string, status: number, details?: unknown) => json({ error: { code, message: "Сообщение сервера", details } }, status);
const requests = () => fetchMock.mock.calls.map(([url, init]) => ({
  url, method: init?.method, headers: new Headers(init?.headers), body: init?.body,
}));
const clients: QueryClient[] = [];

function setup(ui: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

function open(reason?: string) {
  fireEvent.click(screen.getByRole("button", { name: /Подтвердить платный повтор|Повторить отправку подтверждения/ }));
  const dialog = screen.getByRole("dialog");
  if (reason) fireEvent.change(within(dialog).getByLabelText("Причина повтора"), { target: { value: reason } });
  return dialog;
}

function authorize() {
  fireEvent.click(screen.getByRole("button", { name: "Разрешить повтор с возможной оплатой" }));
}

beforeEach(() => {
  sessionStorage.clear();
  identity.actor = "editor-a";
  identity.permissions.clear();
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  setCsrfToken("csrf-test");
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  vi.unstubAllGlobals();
  setCsrfToken(null);
});

it.each(Object.keys(OPERATION_LABEL) as OperationState[])("показывает %s и ограничивает опрос состоянием", (state) => {
  const active = ["queued", "running", "retry"].includes(state);
  const operation = fixture(state, state === "retry" ? { next_attempt_at: "2026-11-25T12:00:00Z" } : {});
  const refresh = vi.fn();
  setup(<OperationStatus operation={operation} refresh={refresh} />);
  expect(screen.getByText(OPERATION_LABEL[state])).toBeVisible();
  expect(pollOperations(operationBusy({ operation }), null)).toBe(active ? 4000 : false);
  expect(pollOperations(active, new Error("connection"))).toBe(false);
  if (active) expect(screen.getByText(/Можно продолжить работу/)).toBeVisible();
  if (state === "retry") expect(screen.getByText(/Назначена на/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Обновить статус" }));
  expect(refresh).toHaveBeenCalledOnce();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("совместим с прежним ответом и доменными итогами мониторинга", () => {
  expect(operationBusy({}, true)).toBe(true);
  expect(operationBusy({ operation: null }, false)).toBe(false);
  setup(<OperationStatus operation={fixture("done")} doneLabel="Частично выполнено" refresh={vi.fn()} />);
  expect(screen.getByText("Частично выполнено")).toBeVisible();
});

it("при ошибке чтения удерживает последний ответ и не предлагает согласие", () => {
  const refresh = vi.fn();
  setup(<OperationStatus operation={authorized()} refresh={refresh} readError={new ApiError(503, "not_ready", "mysql://secret")} />);
  expect(screen.getByText("Исход оплаты неизвестен")).toBeVisible();
  expect(screen.queryByText("mysql://secret")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Подтвердить платный повтор" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Повторить чтение" }));
  expect(refresh).toHaveBeenCalledOnce();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("аудит и диагностика не дают права на подтверждение", () => {
  identity.permissions = new Set(["audit.read", "integrations.diagnose"]);
  setup(<OperationStatus operation={fixture("unknown")} refresh={vi.fn()} />);
  expect(screen.getByText("Предыдущий запрос мог быть оплачен.")).toBeVisible();
  expect(screen.queryByRole("button", { name: "Подтвердить платный повтор" })).not.toBeInTheDocument();
});

it("требует причину, посылает CSRF и один ключ, читает только GET принятого ребёнка", async () => {
  fetchMock.mockResolvedValueOnce(json(child, 202)).mockResolvedValueOnce(json({ operation: fixture("queued", { id: "child-1" }) }));
  setup(<OperationStatus operation={authorized()} refresh={vi.fn()} />);
  const dialog = open();
  expect(within(dialog).getByText(/ещё одному списанию/)).toBeVisible();
  expect(within(dialog).getByRole("button", { name: "Разрешить повтор с возможной оплатой" })).toBeDisabled();
  fireEvent.change(within(dialog).getByLabelText("Причина повтора"), { target: { value: "  Нужен результат  " } });
  authorize();
  expect(await screen.findByText("В очереди")).toBeVisible();
  const [send, read] = requests();
  expect(send).toMatchObject({ url: "/api/v1/jobs/parent-1/retry", method: "POST" });
  expect(send.headers.get("X-CSRF-Token")).toBe("csrf-test");
  expect(send.headers.get("Idempotency-Key")).toMatch(/^[\da-f-]{36}$/);
  expect(JSON.parse(String(send.body))).toEqual({ acknowledge_possible_charge: true, expected_revision: 3, reason: "Нужен результат" });
  expect(read).toMatchObject({ url: child.status_url, method: "GET" });
  expect(read.headers.has("Idempotency-Key")).toBe(false);
  expect(requests()).toHaveLength(2);
});

it("повторяет потерянное подтверждение после перемонтирования с тем же ключом и телом", async () => {
  fetchMock.mockRejectedValueOnce(new Error("connection lost")).mockResolvedValueOnce(json(child, 202))
    .mockResolvedValueOnce(json({ operation: fixture("queued", { id: "child-1" }) }));
  const first = setup(<OperationStatus operation={authorized()} refresh={vi.fn()} />);
  open("Сохранённая причина");
  authorize();
  expect(await screen.findByRole("alert")).toHaveTextContent(/тот же ключ/);
  first.unmount();
  setup(<OperationStatus operation={authorized()} refresh={vi.fn()} />);
  expect(requests()).toHaveLength(1);
  const dialog = open();
  expect(within(dialog).getByLabelText("Причина повтора")).toHaveValue("Сохранённая причина");
  authorize();
  await screen.findByText("В очереди");
  const [firstSend, secondSend] = requests();
  expect(secondSend.headers.get("Idempotency-Key")).toBe(firstSend.headers.get("Idempotency-Key"));
  expect(secondSend.body).toBe(firstSend.body);
});

it("двое сотрудников получают статус одного ребёнка после 202 и 409", async () => {
  fetchMock.mockResolvedValueOnce(json(child, 202)).mockResolvedValueOnce(json({ operation: fixture("queued", { id: "child-1" }) }))
    .mockResolvedValueOnce(apiError("retry_already_authorized", 409, child))
    .mockResolvedValueOnce(json({ operation: fixture("queued", { id: "child-1" }) }));
  const first = setup(<OperationStatus operation={authorized()} refresh={vi.fn()} />);
  open("Первое подтверждение");
  authorize();
  await screen.findByText("В очереди");
  first.unmount();
  identity.actor = "editor-b";
  setup(<OperationStatus operation={authorized()} refresh={vi.fn()} />);
  open("Конкурентное подтверждение");
  authorize();
  expect(await screen.findByText(/Другой сотрудник уже разрешил/)).toBeVisible();
  await screen.findByText("В очереди");
  const calls = requests();
  const sends = calls.filter((call) => call.method === "POST");
  expect(sends).toHaveLength(2);
  expect(sends[0].headers.get("Idempotency-Key")).not.toBe(sends[1].headers.get("Idempotency-Key"));
  expect(calls.filter((call) => call.method === "GET").map((call) => call.url)).toEqual([child.status_url, child.status_url]);
});

it("при конфликте ревизии перечитывает состояние и требует нового согласия", async () => {
  fetchMock.mockResolvedValueOnce(apiError("operation_changed", 409));
  const refresh = vi.fn();
  const first = setup(<OperationStatus operation={authorized()} refresh={refresh} />);
  open("Решение по старой ревизии");
  authorize();
  await screen.findByText(/Состояние изменилось/);
  expect(refresh).toHaveBeenCalledOnce();
  expect(screen.queryByRole("button", { name: "Подтвердить платный повтор" })).not.toBeInTheDocument();
  first.unmount();
  setup(<OperationStatus operation={{ ...authorized(), revision: 4 }} refresh={refresh} />);
  expect(within(open()).getByLabelText("Причина повтора")).toHaveValue("");
  expect(requests()).toHaveLength(1);
});

it("сохраняет ключ обычного старта до определённого ответа и разводит виды проверки", async () => {
  fetchMock.mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(apiError("queue_paused", 503))
    .mockResolvedValueOnce(json({}, 202)).mockResolvedValueOnce(json({}, 202));
  const path = "/personas/persona-1/validations";
  const send = (kind: string) => postOperationIntent("editor-a", path, { body: { kind }, scope: kind });
  await expect(send("check")).rejects.toMatchObject({ status: 0 });
  await expect(send("check")).rejects.toMatchObject({ code: "queue_paused" });
  await send("final");
  await send("check");
  const keys = requests().map((request) => request.headers.get("Idempotency-Key"));
  expect(keys[0]).toBe(keys[1]);
  expect(keys[0]).toBe(keys[3]);
  expect(keys[2]).not.toBe(keys[0]);
});

it.each([
  [[], false, false], [["audit.read"], true, false], [["integrations.diagnose"], false, true],
  [["audit.read", "integrations.diagnose"], true, true],
] as [string[], boolean, boolean][])("разделяет чтение и активную диагностику %j", async (permissions, audit, diagnose) => {
  identity.permissions = new Set(permissions);
  const queue = { name: "queue", title: "Фоновые задачи", status: "configured", verified: false, detail: { service_workers: 0 }, how_to_connect: "" };
  fetchMock.mockImplementation(async (url) => {
    if (url === "/api/v1/jobs/status") return json({ backend: "Celery + Redis", mode: "open", counts: { queued: 2 }, oldest_queued_seconds: null, stale_running: 0, maintenance_at: null });
    if (url === "/api/v1/integrations/queue/check") return json({ ...queue, ok: false, error: "Worker недоступен" });
    return json([queue]);
  });
  setup(<IntegrationsList />);
  await screen.findByText("Настроено, не проверено");
  expect(!!screen.queryByRole("region", { name: "Диагностика очереди" })).toBe(audit);
  expect(!!screen.queryByRole("button", { name: "Проверить соединение" })).toBe(diagnose);
  if (audit) {
    expect(await screen.findByText("Приём открыт", { exact: false })).toBeVisible();
    expect(screen.getByText("Ожидание самой старой операции · нет наблюдения")).toBeVisible();
  }
  expect(requests().some((request) => request.method === "POST")).toBe(false);
  if (diagnose) {
    fireEvent.click(screen.getByRole("button", { name: "Проверить соединение" }));
    expect(await screen.findByText("Worker недоступен")).toBeVisible();
    expect(requests().find((request) => request.method === "POST")?.headers.get("X-CSRF-Token")).toBe("csrf-test");
  }
  await waitFor(() => expect(requests().some((request) => request.url === "/api/v1/jobs/status")).toBe(audit));
});
