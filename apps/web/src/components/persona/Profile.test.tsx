import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ApiError, get, post, postOperationIntent } from "../../api/client";
import type { PassportSchema, PersonaDetail, VersionDetail } from "../../api/types";
import fixtures from "../../demo/fixtures.json";
import { ProfileTab } from "./Profile";

vi.mock("../../lib/auth", () => ({ useAuth: () => ({ me: { id: "editor" }, can: () => true }) }));
vi.mock("../../api/client", async (original) => ({ ...await original<typeof import("../../api/client")>(), get: vi.fn(), post: vi.fn(), postOperationIntent: vi.fn(), pendingOperationIntent: vi.fn(() => null) }));
const schema = fixtures.schema as PassportSchema;
const version = { id: "version-1", revision: 1, state: "draft", passport: fixtures.seed[0].passport } as unknown as VersionDetail;
const persona = { id: "persona-1", capabilities: { can_edit: true }, source_materials: [{ kind: "original_legend" }] } as PersonaDetail;
const result = { id: "run-1", version_id: version.id, base_revision: 1, sections: ["legend", "family"], protected_paths: ["legend.occupation"], skill_draft_revision: null, status: "done", operation: null, created_at: "2026-01-01T12:00:00Z", review: null, result: { sections: { legend: { fields: { age_range: { kind: "source", value: "45 лет", quote: "45 лет" }, occupation: { kind: "hypothesis", value: "Учитель", quote: null } }, narrative_hypothesis: "Живёт в городе" }, family: { fields: { household: { kind: "unknown", value: null, quote: null } }, narrative_hypothesis: null } }, unknown_paths: ["family.household"], conflicts: [{ paths: ["legend.occupation"], text: "Разные сведения о работе" }], questions: [{ paths: ["family.household"], text: "Где живёт?" }] } };
const clients: QueryClient[] = [];
function setup(dirty = false, v = version) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } }); clients.push(client);
  return render(<QueryClientProvider client={client}><ProfileTab persona={persona} schema={schema} version={v} dirty={dirty} busy={false} setBusy={vi.fn()} /></QueryClientProvider>);
}
beforeEach(() => {
  vi.mocked(get).mockReset(); vi.mocked(post).mockReset(); vi.mocked(postOperationIntent).mockReset();
  vi.mocked(get).mockImplementation(async (path) => path.endsWith("/profile-runs") ? [result] : path.endsWith("/profile-runs/run-1") ? result : version);
});
afterEach(() => { cleanup(); clients.splice(0).forEach((c) => c.clear()); });
it("сопоставляет предложения с сохранёнными полями и показывает пробелы, вопросы и защиту", async () => {
  setup(); expect(await screen.findByText("Гипотеза ИИ: Учитель")).toBeVisible();
  expect(screen.getByText("Из описания: 45 лет")).toBeVisible(); expect(screen.getByText("Цитата: «45 лет»")).toBeVisible();
  expect(screen.getByText("Ручное значение защищено от замены.")).toBeVisible(); expect(screen.getByText("Пробелы")).toBeVisible();
  expect(screen.getByText(/Разные сведения о работе/)).toBeVisible(); expect(screen.getByText(/Где живёт/)).toBeVisible();
  expect(screen.getByText("Принять выбранные разделы")).toBeDisabled(); expect(postOperationIntent).not.toHaveBeenCalled();
});
it("запускает весь профиль или отдельный раздел только по кнопке", async () => {
  vi.mocked(postOperationIntent).mockResolvedValue(result); setup();
  fireEvent.click(await screen.findByText("Подготовить все разделы"));
  await waitFor(() => expect(postOperationIntent).toHaveBeenCalledWith("editor", "/personas/persona-1/profile-runs", { body: { version_id: "version-1", expected_revision: 1 } }));
  fireEvent.change(screen.getByLabelText("Повторить отдельный раздел"), { target: { value: "family" } }); fireEvent.click(screen.getByText("Подготовить раздел"));
  await waitFor(() => expect(postOperationIntent).toHaveBeenLastCalledWith("editor", "/personas/persona-1/profile-runs", { body: { version_id: "version-1", expected_revision: 1, sections: ["family"] } }));
});
it("применяет выбранные разделы и перечитывает паспорт", async () => {
  const review = { revision: 2, applied_paths: ["legend.age_range"], skipped_paths: { "legend.occupation": "manual" } };
  let applied = false;
  vi.mocked(post).mockImplementation(async () => { applied = true; return review; });
  vi.mocked(get).mockImplementation(async (path) => path.endsWith("/profile-runs") ? [result] : path.endsWith("/profile-runs/run-1") ? (applied ? { ...result, review } : result) : { ...version, revision: 2 });
  setup(); await screen.findByText("Гипотеза ИИ: Учитель");
  fireEvent.click(screen.getByLabelText("Принять раздел Легенда и биография")); fireEvent.click(screen.getByText("Принять выбранные разделы"));
  expect(await screen.findByText("Решение сохранено")).toBeVisible();
  expect(post).toHaveBeenCalledWith("/personas/persona-1/profile-runs/run-1/apply", { expected_revision: 1, sections: ["legend"] });
  expect(screen.getByText(/сохранена ручная правка/)).toBeVisible();
  expect(get).toHaveBeenCalledWith("/personas/persona-1/versions/version-1");
});
it("не позволяет запускать или применять с несохранёнными изменениями", async () => {
  setup(true); await screen.findByText("Гипотеза ИИ: Учитель"); fireEvent.click(screen.getByLabelText("Принять раздел Легенда и биография"));
  expect(screen.getByText("Сначала сохраните ручные изменения паспорта.")).toBeVisible();
  expect(screen.getByText("Подготовить все разделы")).toBeDisabled(); expect(screen.getByText("Принять выбранные разделы")).toBeDisabled();
});
it("при конфликте ревизии обновляет паспорт и сохраняет выбор", async () => {
  vi.mocked(post).mockRejectedValue(new ApiError(409, "revision_conflict", "conflict")); setup(); await screen.findByText("Гипотеза ИИ: Учитель");
  fireEvent.click(screen.getByLabelText("Принять раздел Легенда и биография")); fireEvent.click(screen.getByText("Принять выбранные разделы"));
  expect(await screen.findByRole("alert")).toHaveTextContent("Паспорт изменился"); expect(screen.getByLabelText("Принять раздел Легенда и биография")).toBeChecked();
  expect(get).toHaveBeenCalledWith("/personas/persona-1/versions/version-1");
});
it("после потери ответа проверяет решение без повторного POST", async () => {
  const review = { revision: 2, applied_paths: ["legend.age_range"], skipped_paths: {} };
  let calls = 0;
  vi.mocked(post).mockRejectedValue(new ApiError(0, "network", "network"));
  vi.mocked(get).mockImplementation(async (path) => path.endsWith("/profile-runs") ? [result] : path.endsWith("/profile-runs/run-1") ? (++calls > 1 ? { ...result, review } : result) : { ...version, revision: 2 });
  setup(); await screen.findByText("Гипотеза ИИ: Учитель"); fireEvent.click(screen.getByLabelText("Принять раздел Легенда и биография")); fireEvent.click(screen.getByText("Принять выбранные разделы"));
  expect(await screen.findByText("Решение сохранено")).toBeVisible(); expect(post).toHaveBeenCalledTimes(1); expect(screen.queryByText("Принять выбранные разделы")).not.toBeInTheDocument();
});

it("не сравнивает результат с данными другой версии паспорта", async () => {
  setup(false, { ...version, id: "version-2" }); await screen.findByText("Гипотеза ИИ: Учитель");
  expect(screen.getByText(/Результат относится к другой версии паспорта/)).toBeVisible();
  expect(screen.getAllByText("Сохранено: выберите версию запуска").length).toBeGreaterThan(0);
  fireEvent.click(screen.getByLabelText("Принять раздел Легенда и биография")); expect(screen.getByText("Принять выбранные разделы")).toBeDisabled();
});


it("обновляет пустую историю без запроса несуществующего запуска", async () => {
  vi.mocked(get).mockImplementation(async (path) => path.endsWith("/profile-runs") ? [] : version);
  setup();
  await screen.findByText("Подготовка ещё не запускалась");
  fireEvent.click(screen.getByText("Обновить данные"));
  await waitFor(() => expect(get).toHaveBeenCalledWith("/personas/persona-1/versions/version-1"));
  expect(get).not.toHaveBeenCalledWith("/personas/persona-1/profile-runs/undefined");
});
