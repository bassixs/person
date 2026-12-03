import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, get, postOperationIntent, put } from "../../api/client";
import type { MonitorSettings, TopicDetail } from "../../api/types";
import { FindingsQueue, MonitoringOverviewPage, TopicMonitoringPanel } from "./Monitoring";

vi.mock("../../api/client", async (original) => ({
  ...await original<typeof import("../../api/client")>(),
  get: vi.fn(),
  put: vi.fn(),
  post: vi.fn(),
  postOperationIntent: vi.fn(),
}));
vi.mock("../../lib/auth", () => ({ useAuth: () => ({ can: () => true }) }));

const settings: MonitorSettings = {
  budget_limits_enabled: false, topic_id: "topic-1", enabled: false, frequency: "daily", source_ids: ["source-1"],
  keywords: "", web_search: true, max_items_per_run: 20, monthly_budget_rub: 300,
  month_spent_rub: 0, month_spend_uncertain: false, next_run_at: null, last_run_at: null,
  web_search_state: "unavailable", llm_configured: false,
};
const topic = { id: "topic-1", active_version: { id: "version-1" } } as TopicDetail;
const clients: QueryClient[] = [];

function setup(ui: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  clients.push(client);
  render(<QueryClientProvider client={client}><MemoryRouter>{ui}</MemoryRouter></QueryClientProvider>);
  return client;
}

beforeEach(() => {
  vi.mocked(get).mockReset();
  vi.mocked(put).mockReset();
  vi.mocked(get).mockImplementation(async (path) => {
    if (path.endsWith("/monitoring")) return { ...settings };
    if (path === "/sources") return [{ id: "source-1", name: "Новости района", status: "active" }];
    return [];
  });
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((c) => c.clear());
});

describe("Мониторинг", () => {
  it("отличает подтверждённый ноль от неполного расхода", async () => {
    const client = setup(<TopicMonitoringPanel topic={topic} />);
    expect(await screen.findByText("Потрачено в этом месяце: 0.00 ₽")).toBeVisible();
    expect(screen.getByText("Лимит расходов отключён")).toBeVisible();
    expect(screen.queryByRole("spinbutton", { name: /бюджет/i })).toBeNull();
    act(() => {
      client.setQueryData(["monitoring", "settings", topic.id], { ...settings, month_spend_uncertain: true });
    });
    expect(await screen.findByText("Подтверждено: 0.00 ₽ · Есть несверенные расходы")).toBeVisible();
    expect(screen.queryByText("Потрачено в этом месяце: 0.00 ₽")).toBeNull();
  });

  it("показывает ошибку настроек и позволяет повторить загрузку", async () => {
    vi.mocked(get).mockRejectedValueOnce(new ApiError(503, "unavailable", "Настройки недоступны"));
    setup(<TopicMonitoringPanel topic={topic} />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось получить данные");
    fireEvent.click(screen.getByRole("button", { name: "Повторить" }));
    expect(await screen.findByRole("button", { name: "Запустить сейчас" })).toBeEnabled();
  });

  it("показывает ошибку общей страницы", async () => {
    vi.mocked(get).mockRejectedValue(new ApiError(503, "unavailable", "Мониторинг недоступен"));
    setup(<MonitoringOverviewPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось получить данные");
  });

  it("показывает ошибку очереди вместо сообщения об отсутствии находок", async () => {
    vi.mocked(get).mockRejectedValue(new ApiError(503, "unavailable", "Не удалось загрузить находки"));
    setup(<FindingsQueue />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось получить данные");
    expect(screen.queryByText("Новых находок нет.")).not.toBeInTheDocument();
  });

  it("сохраняет введённые настройки при обновлении данных и требует сохранить перед запуском", async () => {
    const client = setup(<TopicMonitoringPanel topic={topic} />);
    const run = await screen.findByRole("button", { name: "Запустить сейчас" });
    expect(run).toBeEnabled();
    fireEvent.change(screen.getAllByRole("combobox")[0], { target: { value: "weekly" } });
    expect(run).toBeDisabled();
    act(() => {
      client.setQueryData<MonitorSettings>(["monitoring", "settings", topic.id], { ...settings, month_spent_rub: 4 });
    });
    expect(screen.getAllByRole("combobox")[0]).toHaveValue("weekly");
    vi.mocked(put).mockResolvedValue({ ...settings, frequency: "weekly" });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(put).toHaveBeenCalledWith(`/topics/${topic.id}/monitoring`, expect.objectContaining({ frequency: "weekly" })));
    await waitFor(() => expect(run).toBeEnabled());
  });

  it("после ошибки чтения сохраняет ввод настроек и повторяет только GET", async () => {
    let readFails = false;
    const run = {
      id: "run-1", status: "queued", created_at: "2026-11-25T12:00:00Z",
      trigger: "schedule", log: [], cost_rub: null,
      operation: {
        id: "operation-1", kind: "monitor", state: "queued", queued_at: "2026-11-25T12:00:00Z",
        revision: 1, can_authorize_retry: false,
      },
    };
    const getBaseline = vi.mocked(get).getMockImplementation()!;
    vi.mocked(get).mockImplementation(async (path, query) => {
      if (path.endsWith("/monitoring/runs")) {
        if (readFails) throw new ApiError(503, "not_ready", "details");
        return [run];
      }
      return getBaseline(path, query);
    });
    setup(<TopicMonitoringPanel topic={topic} />);
    expect(await screen.findByText("В очереди")).toBeVisible();
    const keywords = screen.getByLabelText("На что обратить внимание");
    fireEvent.change(keywords, { target: { value: "Сроки ремонта" } });
    readFails = true;
    fireEvent.click(screen.getByRole("button", { name: "Обновить статус" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось обновить статус");
    expect(keywords).toHaveValue("Сроки ремонта");
    expect(screen.getByText("В очереди")).toBeVisible();
    readFails = false;
    fireEvent.click(screen.getByRole("button", { name: "Повторить чтение" }));
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
    expect(keywords).toHaveValue("Сроки ремонта");
    expect(postOperationIntent).not.toHaveBeenCalled();
    expect(put).not.toHaveBeenCalled();
  });
});
