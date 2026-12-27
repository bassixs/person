import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ApiError, get } from "../../api/client";
import { submitSandbox, type SandboxTask } from "../../api/taskSandbox";
import { Sandbox } from "./Sandbox";

vi.mock("../../lib/auth", () => ({ useAuth: () => ({ me: { id: "editor" }, can: () => true }) }));
vi.mock("../../api/client", async (original) => ({ ...await original<typeof import("../../api/client")>(), get: vi.fn() }));
vi.mock("../../api/taskSandbox", async (original) => ({ ...await original<typeof import("../../api/taskSandbox")>(), submitSandbox: vi.fn() }));

const task: SandboxTask = {
  id: "run", title: "Тест материала", created_at: "2026-01-01T10:00:00Z", finished_at: null,
  materials: [], passports: [], analysis_status: null, analysis: null, context_freshness: null, context: null,
  perspective_status: null, perspectives: null, output_status: null, output: null, confirmed_cost_rub: "0", cost_uncertain: false,
  operation: {
    id: "op", parent_id: null, kind: "task_context", state: "queued", revision: 1, attempt: 0, max_attempts: 3,
    queued_at: null, next_attempt_at: null, reason_code: null, message: null, can_authorize_retry: false,
  },
};

const clients: QueryClient[] = [];
function setup(route = "/lab/sandbox") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  clients.push(client);
  return render(<MemoryRouter initialEntries={[route]}><QueryClientProvider client={client}><Sandbox /></QueryClientProvider></MemoryRouter>);
}
beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  vi.mocked(get).mockResolvedValue(task);
  vi.mocked(submitSandbox).mockResolvedValue({ id: "run" });
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
});

it("отправляет испытание только по явной команде и восстанавливает его чтением", async () => {
  const view = setup();
  const launch = screen.getByRole("button", { name: "Запустить испытание" });
  expect(launch).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Комментарий"), { target: { value: "Работы начались утром" } });
  expect(submitSandbox).not.toHaveBeenCalled();
  fireEvent.click(launch);
  expect(await screen.findByText("В очереди")).toBeVisible();
  expect(submitSandbox).toHaveBeenCalledWith("editor", expect.objectContaining({ comment: "Работы начались утром", topicId: "" }));
  view.unmount();
  setup();
  expect(await screen.findByText("В очереди")).toBeVisible();
  expect(submitSandbox).toHaveBeenCalledTimes(1);
});

it("при неоднозначности подставляет выбранную тему без автоматического запуска", async () => {
  vi.mocked(get).mockImplementation(async (path) => path === "/topics" ? { items: [], total: 0 } : ({
    ...task, operation: { ...task.operation, state: "done" }, context_freshness: "current",
    context: {
      status: "topic_selection_required", as_of: "2026-01-01", topic: null,
      candidates: [{ topic_id: "topic-1", title: "Ремонт остановок", version_id: "v", content_hash: "hash" }],
      confirmed: [], hypotheses: [], contradictions: [], unavailable_claims: [], unknown: [], dossier_conflicts: [], knowledge: [],
    },
  }));
  setup("/lab/sandbox?trial=run");
  fireEvent.click(await screen.findByRole("button", { name: "Выбрать тему Ремонт остановок" }));
  expect(screen.getByLabelText("Утверждённая тема")).toHaveValue("topic-1");
  expect(submitSandbox).not.toHaveBeenCalled();
  fireEvent.change(screen.getByLabelText("Комментарий"), { target: { value: "Работы начались утром" } });
  fireEvent.click(screen.getByRole("button", { name: "Запустить испытание" }));
  await waitFor(() => expect(submitSandbox).toHaveBeenCalledWith("editor", expect.objectContaining({ topicId: "topic-1" })));
});

it("скрывает устаревшие черновики и уточняет расходы при неизвестном исходе", async () => {
  vi.mocked(get).mockResolvedValue({
    ...task, context_freshness: "stale", output_status: "done", output: { variants: [{ text: "Устаревший черновик" }] },
    operation: { ...task.operation, state: "unknown" }, confirmed_cost_rub: "1.25", cost_uncertain: true,
  });
  setup("/lab/sandbox?trial=run");
  expect(await screen.findByText("Исход оплаты неизвестен")).toBeVisible();
  expect(screen.getByText("1,25 ₽")).toBeVisible();
  expect(screen.getByText(/Итоговая стоимость неизвестна/)).toBeVisible();
  expect(screen.queryByText("Устаревший черновик")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Подготовить новое|Запустить испытание/ })).not.toBeInTheDocument();
  expect(submitSandbox).not.toHaveBeenCalled();
});

it("обновляет статус после ошибки чтения без повторного запуска", async () => {
  vi.mocked(get).mockRejectedValueOnce(new ApiError(503, "unavailable", "technical details"));
  setup("/lab/sandbox?trial=run");
  expect(await screen.findByText("Не удалось загрузить испытание")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Повторить" }));
  expect(await screen.findByText("В очереди")).toBeVisible();
  expect(screen.queryByText("technical details")).not.toBeInTheDocument();
  expect(submitSandbox).not.toHaveBeenCalled();
});

it("останавливает новый запуск при отказе допуска из-за неизвестной оплаты", async () => {
  vi.mocked(submitSandbox).mockRejectedValueOnce(new ApiError(409, "payment_confirmation_required", "held"));
  setup();
  fireEvent.change(screen.getByLabelText("Комментарий"), { target: { value: "Проверяемый материал" } });
  const launch = screen.getByRole("button", { name: "Запустить испытание" });
  fireEvent.click(launch);
  expect(await screen.findByText(/сначала нужна сверка в предыдущем испытании/)).toBeVisible();
  expect(launch).toBeDisabled();
  expect(submitSandbox).toHaveBeenCalledTimes(1);
});

it.each([true, false])("показывает анализ и исторические отчёты без повторного запуска (новый формат %s)", async modern => {
  const question = "Какие измерения попадут в диагностический лист?";
  vi.mocked(get).mockImplementation(async path => path === "/topics" ? { items: [], total: 0 } : ({
    ...task, operation: { ...task.operation, state: "done" }, perspective_status: "done",
    passports: [{ persona_id: "one", version_id: "v", name: "Игорь Давыдов", label: "1.0" }],
    perspectives: {
      skill: "persona-analyst", version: "1.0", model: "fixture", rules_version: modern ? "3" : "1",
      shared_focuses: [], evidence_refs: [{ ref: "E1", kind: "material", object_id: null }],
      perspectives: [{ persona_id: "one", attention: [{
        evidence: ["E1"], focus: "evidence", question, information_gap: modern ? question : "Описание процедуры",
        ...(modern ? { quote: "предварительную смету", analysis: "Механик различает измерение и оценку ремонта.", basis: ["legend.occupation", "legend.age_range", "family.household", "portrait", "speech.vocabulary"] } : {}),
      }] }],
    },
  }));
  setup("/lab/sandbox?trial=run");
  expect(await screen.findByText(question)).toBeVisible();
  expect(screen.getAllByText(question, { exact: false })).toHaveLength(1);
  if (modern) {
    expect(screen.getByText("«предварительную смету»")).toBeVisible();
    expect(screen.getByText(/Механик различает/)).toBeVisible();
    expect(screen.getByText("Профессия · Биография · Семья и окружение · Портрет · Речь")).toBeVisible();
  } else {
    expect(screen.getByText(/Описание процедуры/)).toBeVisible();
  }
  expect(submitSandbox).not.toHaveBeenCalled();
});
