import type { ComponentProps } from "react";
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
const persona = { id: "persona-1", ai_configured: true, capabilities: { can_edit: true }, source_materials: [{ kind: "original_legend" }] } as PersonaDetail;
const result = { id: "run-1", version_id: version.id, base_revision: 1, sections: ["legend", "family"], protected_paths: ["legend.occupation"], skill_draft_revision: null, status: "done", operation: null, created_at: "2026-01-01T12:00:00Z", review: null, result: { sections: { legend: { fields: { age_range: { kind: "source", value: "45 лет", quote: "45 лет" }, occupation: { kind: "hypothesis", value: "Учитель", quote: null } }, narrative_hypothesis: "Живёт в городе" }, family: { fields: { household: { kind: "unknown", value: null, quote: null } }, narrative_hypothesis: null } }, unknown_paths: ["family.household"], conflicts: [{ paths: ["legend.occupation"], text: "Разные сведения о работе" }], questions: [{ paths: ["family.household"], text: "Где живёт?" }] } };
const clients: QueryClient[] = [];
function setup(dirty = false, v = version, studio?: ComponentProps<typeof ProfileTab>["studio"]) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } }); clients.push(client);
  return render(<QueryClientProvider client={client}><ProfileTab persona={persona} schema={schema} version={v} dirty={dirty} busy={false} setBusy={vi.fn()} studio={studio} /></QueryClientProvider>);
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

const studioRun = {
  ...result, mode: "complete", result: { ...result.result,
    portrait_fragments: [{ text: "Вариант цельного описания", kind: "source", paths: ["legend.age_range"] }],
    traits: { directness: { value: 3, rationale: "Смешанные свидетельства", paths: ["legend.age_range"] } },
  },
};

it("запрашивает оба режима с одной ревизией без выбора разделов", async () => {
  vi.mocked(postOperationIntent).mockResolvedValue(studioRun);
  setup(false, version, { onApplied: vi.fn(), onFinding: vi.fn() });
  const complete = await screen.findByRole("button", { name: "Подготовить дополнение" });
  await waitFor(() => expect(complete).toBeEnabled());
  expect(postOperationIntent).not.toHaveBeenCalled();
  fireEvent.click(complete);
  await waitFor(() => expect(postOperationIntent).toHaveBeenLastCalledWith("editor", "/personas/persona-1/profile-runs", { body: { expected_revision: 1, version_id: "version-1", mode: "complete" } }));
  fireEvent.click(screen.getByRole("button", { name: "Подготовить пересборку" }));
  await waitFor(() => expect(postOperationIntent).toHaveBeenLastCalledWith("editor", "/personas/persona-1/profile-runs", { body: { expected_revision: 1, version_id: "version-1", mode: "rebuild" } }));
});

it("передаёт только выбранные пути и защищает ручное поле", async () => {
  vi.mocked(get).mockImplementation(async (path) => path.endsWith("/profile-runs") ? [studioRun] : path.endsWith("/run-1") ? studioRun : version);
  vi.mocked(post).mockResolvedValue({ revision: 2, applied_version_id: version.id, applied_revision: 2, applied_paths: ["portrait"], skipped_paths: {} });
  const onApplied = vi.fn();
  setup(false, version, { onApplied, onFinding: vi.fn() });
  await screen.findByText("Вариант цельного описания");
  fireEvent.click(screen.getByText(/Поля девяти разделов/));
  expect(screen.getByRole("checkbox", { name: /Род занятий/ })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Снять выбор" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Цельное описание" }));
  expect(screen.getAllByText(/Часть оснований не выбрана/)[0]).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Применить выбранное" }));
  await waitFor(() => expect(onApplied).toHaveBeenCalledWith(version.id));
  expect(post).toHaveBeenCalledWith("/personas/persona-1/profile-runs/run-1/apply", { expected_revision: 1, paths: ["portrait"] });
});

it("перед пересборкой сохраняет прежний паспорт до явного подтверждения", async () => {
  const rebuild = { ...studioRun, mode: "rebuild" };
  vi.mocked(get).mockImplementation(async (path) => path.endsWith("/profile-runs") ? [rebuild] : path.endsWith("/run-1") ? rebuild : { ...version, id: "replacement" });
  vi.mocked(post).mockResolvedValue({ revision: 1, applied_version_id: "replacement", applied_revision: 1, applied_paths: ["portrait"], skipped_paths: {} });
  const onApplied = vi.fn();
  setup(false, version, { onApplied, onFinding: vi.fn() });
  fireEvent.click(await screen.findByRole("button", { name: "Применить как новый черновик" }));
  expect(screen.getByRole("dialog")).toHaveTextContent("Предыдущий паспорт целиком останется в истории");
  expect(post).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Отмена" }));
  expect(post).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Применить как новый черновик" }));
  fireEvent.click(screen.getByRole("button", { name: "Заменить черновик" }));
  await waitFor(() => expect(onApplied).toHaveBeenCalledWith("replacement"));
  expect(post).toHaveBeenCalledTimes(1);
});

it.each([
  ["done", "original", "unknown", true],
  ["done", "other", "unknown", false],
  ["running", "original", "unknown", false],
  ["failed", "original", "unknown", false],
  ["done", "original", "held", false],
] as const)("после повтора %s для %s при %s доступность запуска %s", async (state, parent, originalState, enabled) => {
  const operation = { kind: "skill_card", revision: 1, attempt: 1, max_attempts: 1, can_authorize_retry: false };
  const old = { ...studioRun, id: "original-run", mode: "rebuild", status: "failed", result: null,
    operation: { ...operation, state: originalState, id: "original", parent_id: null } };
  const child = { ...studioRun, mode: "rebuild", status: state, result: state === "done" ? studioRun.result : null,
    operation: { ...operation, id: "child", parent_id: parent, state } };
  vi.mocked(get).mockImplementation(async (path) => path.endsWith("/profile-runs") ? [child, old] : child);
  setup(false, version, { onApplied: vi.fn(), onFinding: vi.fn() });
  await screen.findByText(/исход неизвестен|приостановлено/i, { selector: "option" });
  for (const name of ["Подготовить дополнение", "Подготовить пересборку"]) {
    expect(screen.getByRole("button", { name })).toHaveProperty("disabled", !enabled);
  }
  expect(postOperationIntent).not.toHaveBeenCalled();
});

it("отправляет отчёт на доработку только по явному подтверждению", async () => {
  const started = vi.fn();
  vi.mocked(postOperationIntent).mockResolvedValue({ ...studioRun, mode: "refine" });
  setup(false, version, { onApplied: vi.fn(), onFinding: vi.fn(), refineId: "check-7", onRefineStarted: started });
  const button = await screen.findByRole("button", { name: "Подготовить изменения · платно" });
  await waitFor(() => expect(button).toBeEnabled());
  expect(postOperationIntent).not.toHaveBeenCalled();
  fireEvent.click(button);
  fireEvent.click(button);
  await waitFor(() => expect(started).toHaveBeenCalledWith("run-1"));
  expect(postOperationIntent).toHaveBeenCalledTimes(1);
  expect(postOperationIntent).toHaveBeenCalledWith("editor", "/personas/persona-1/profile-runs", { body: {
    expected_revision: 1, version_id: version.id, mode: "refine", validation_id: "check-7",
  } });
  expect(post).not.toHaveBeenCalled();
});

it("показывает доработку без автопринятия и применяет только выбранное в новый черновик", async () => {
  const refined = { ...studioRun, mode: "refine", protected_paths: [] };
  vi.mocked(get).mockImplementation(async path => path.endsWith("/profile-runs") ? [refined] : path.endsWith("/run-1") ? refined : version);
  vi.mocked(post).mockResolvedValue({ revision: 2, applied_version_id: "new-draft", applied_revision: 2, applied_paths: ["portrait"], skipped_paths: {} });
  const onApplied = vi.fn();
  setup(false, version, { onApplied, onFinding: vi.fn() });
  const accept = await screen.findByText("Принять выбранное в новый черновик");
  expect(accept).toBeDisabled();
  expect(post).not.toHaveBeenCalled();
  fireEvent.click(screen.getByLabelText("Цельное описание"));
  fireEvent.click(accept);
  await waitFor(() => expect(onApplied).toHaveBeenCalledWith("new-draft"));
  expect(post).toHaveBeenCalledWith("/personas/persona-1/profile-runs/run-1/apply", { expected_revision: 1, paths: ["portrait"] });
  expect(postOperationIntent).not.toHaveBeenCalled();
});
