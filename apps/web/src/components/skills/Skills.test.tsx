import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ApiError, get, post, postOperationIntent, put } from "../../api/client";
import { SkillEditor, SkillsCatalog } from "./Skills";
import { LabPage } from "../../pages/Lab";
vi.mock("../Ambient", () => ({ useAmbient: () => {} }));

const identity = vi.hoisted(() => ({ permissions: new Set<string>() }));
vi.mock("../../lib/auth", () => ({ useAuth: () => ({ me: { id: "employee" }, can: (p: string) => identity.permissions.has(p) }) }));
vi.mock("../../api/client", async (original) => ({ ...await original<typeof import("../../api/client")>(), get: vi.fn(), put: vi.fn(), post: vi.fn(), postOperationIntent: vi.fn(), pendingOperationIntent: vi.fn(() => null) }));
const definition = { instruction: "Исходная инструкция", input_schema: { min_materials: 1, max_materials: 10, max_material_chars: 20000, max_total_chars: 60000 }, output_schema: { max_summary_chars: 4000, max_items_per_section: 40, required_sections: [] } };
const version = { label: "1.0", source_revision: null, definition, input_json_schema: {}, output_json_schema: {} };
const initial = { skill: { slug: "topic-researcher", title: "Карточка понимания", description: "Описание" }, draft: { revision: 1, definition, input_json_schema: {}, output_json_schema: {} }, published: [version], active: "1.0", previous: null };
const clients: QueryClient[] = [];
function setup(path = "/lab/skills/topic-researcher") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  clients.push(client);
  const router = createMemoryRouter([{ path: "/lab/skills", element: <SkillsCatalog /> }, { path: "/lab/skills/:slug", element: <SkillEditor /> }], { initialEntries: [path] });
  render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>);
}
beforeEach(() => {
  identity.permissions = new Set(["topic.read_all", "topic.edit", "topic.approve", "knowledge.read"]);
  vi.mocked(get).mockReset(); vi.mocked(put).mockReset(); vi.mocked(post).mockReset(); vi.mocked(postOperationIntent).mockReset();
  vi.mocked(get).mockImplementation(async (path) => path === "/skills" ? [initial.skill] : path === "/knowledge" ? { items: [{ id: "material-1", title: "Материал", text_chars: 20 }], total: 1 } : path.endsWith("/runs") ? [] : initial);
});
afterEach(() => { cleanup(); clients.splice(0).forEach((c) => c.clear()); });
it("загружает каталог и показывает только доступные действия", async () => {
  identity.permissions = new Set(["topic.read_all"]); setup("/lab/skills");
  expect(await screen.findByRole("link", { name: /Карточка понимания/ })).toHaveAttribute("href", "/lab/skills/topic-researcher");
  cleanup();
  setup("/lab/skills/topic-researcher");
  expect(await screen.findByLabelText("Инструкция для навыка")).toHaveAttribute("readonly");
  expect(screen.queryByText("Запустить навык")).not.toBeInTheDocument();
  expect(screen.queryByText("Опубликовать черновик")).not.toBeInTheDocument();
});
it("сохраняет правки при конфликте и требует явного решения", async () => {
  vi.mocked(put).mockRejectedValueOnce(new ApiError(409, "skill_version_conflict", "conflict"));
  setup(); const input = await screen.findByLabelText("Инструкция для навыка");
  fireEvent.change(input, { target: { value: "Мой текст" } }); fireEvent.click(screen.getByText("Сохранить черновик"));
  expect(await screen.findByText(/Ваш ввод сохранён/)).toBeVisible(); expect(input).toHaveValue("Мой текст");
  expect(screen.getByText("Сохранить черновик")).toBeDisabled();
  fireEvent.click(screen.getByText(/Использовать мой текст с актуальной ревизией/));
  vi.mocked(put).mockResolvedValueOnce({ ...initial, draft: { ...initial.draft, revision: 2, definition: { ...definition, instruction: "Мой текст" } } });
  fireEvent.click(screen.getByText("Сохранить черновик"));
  await waitFor(() => expect(put).toHaveBeenLastCalledWith("/skills/topic-researcher/draft", expect.objectContaining({ expected_revision: 1, definition: expect.objectContaining({ instruction: "Мой текст" }) })));
});
it("защищает правки при переключении версий", async () => {
  setup(); const input = await screen.findByLabelText("Инструкция для навыка"); fireEvent.change(input, { target: { value: "Изменено" } });
  fireEvent.change(screen.getByLabelText("Версия для просмотра"), { target: { value: "1.0" } });
  expect(await screen.findByRole("dialog")).toBeVisible(); fireEvent.click(screen.getByText("Остаться")); expect(input).toHaveValue("Изменено");
  fireEvent.change(screen.getByLabelText("Версия для просмотра"), { target: { value: "1.0" } }); fireEvent.click(screen.getByText("Уйти без сохранения")); expect(screen.getByLabelText("Инструкция для навыка")).toHaveValue("Исходная инструкция");
});
it("передаёт ревизии для публикации, активации и возврата", async () => {
  const published = { ...initial, published: [...initial.published, { ...version, label: "r1", source_revision: 1 }] };
  vi.mocked(post).mockResolvedValueOnce(published).mockResolvedValueOnce({ ...published, active: "r1", previous: "1.0" }).mockResolvedValueOnce({ ...published, previous: "r1" });
  setup(); fireEvent.click(await screen.findByText("Опубликовать черновик"));
  await screen.findByRole("option", { name: "Версия r1" });
  fireEvent.change(screen.getByLabelText("Версия для просмотра"), { target: { value: "r1" } }); fireEvent.click(screen.getByText("Сделать рабочей"));
  fireEvent.click(await screen.findByText("Вернуть 1.0"));
  await waitFor(() => expect(post).toHaveBeenCalledTimes(3));
  expect(post).toHaveBeenNthCalledWith(1, "/skills/topic-researcher/versions", { expected_revision: 1 });
  expect(post).toHaveBeenNthCalledWith(2, "/skills/topic-researcher/activate", { version: "r1", expected_active: "1.0" });
  expect(post).toHaveBeenNthCalledWith(3, "/skills/topic-researcher/rollback", { expected_active: "r1" });
});
it("запускает сохранённую ревизию только по действию сотрудника", async () => {
  const operation = { id: "op", kind: "skill_card", state: "unknown", revision: 1, message: "Исход неизвестен", can_authorize_retry: false };
  const result = { id: "run-1", title: "Проверка", version: "d1", draft_revision: 1, model: null, status: "unknown", confirmed_cost_rub: "0", cost_uncertain: true, operation, result: null };
  vi.mocked(postOperationIntent).mockResolvedValue(result); vi.mocked(get).mockImplementation(async (path) => path.endsWith("/runs/run-1") ? result : path === "/knowledge" ? { items: [{ id: "material-1", title: "Материал", text_chars: 20 }] } : path.endsWith("/runs") ? [] : initial);
  setup(); fireEvent.change(await screen.findByLabelText("Название проверки"), { target: { value: "Проверка" } }); fireEvent.click(await screen.findByText("Материал")); fireEvent.click(screen.getByText("Запустить"));
  expect(await screen.findByText("Исход неизвестен")).toBeVisible(); expect(screen.getByText("Предыдущий запрос мог быть оплачен.")).toBeVisible(); expect(screen.getByText(/Есть расходы с неизвестной стоимостью/)).toBeVisible();
  expect(postOperationIntent).toHaveBeenCalledTimes(1); expect(postOperationIntent).toHaveBeenCalledWith("employee", "/skills/topic-researcher/draft/runs", { body: { title: "Проверка", material_ids: ["material-1"], expected_revision: 1 } });
});
it("показывает результат, цитату и ссылку на исходный материал", async () => {
  const completed = { id: "run-2", title: "Готово", version: "1.0", draft_revision: null, model: "test-model", status: "done", confirmed_cost_rub: "0.000000000001", cost_uncertain: false, created_at: "2026-01-01T00:00:00Z", operation: null, result: { card: { summary: "Резюме", known_facts: [{ text: "Сведение", refs: [{ material: "M1", quote: "Цитата" }] }], unverified_claims: [{ text: "Не подтверждено", reason: "Нет цитаты" }], conflicts: [], open_questions: [], gaps: [] }, sources: [{ ref: "M1", material_id: "material-1", title: "Исходный материал", text_sha256: "hash" }] } };
  vi.mocked(get).mockImplementation(async (path) => path.endsWith("/runs/run-2") ? completed : path.endsWith("/runs") ? [completed] : path === "/knowledge" ? { items: [], total: 0 } : initial);
  setup(); fireEvent.click(await screen.findByRole("button", { name: /Готово/ }));
  expect(await screen.findByText("Резюме")).toBeVisible(); expect(screen.getByText("Не подтверждено")).toBeVisible();
  expect(screen.getByRole("link", { name: "Исходный материал" })).toHaveAttribute("href", "/context/knowledge?material=material-1");
  expect(screen.getByText(/модель: test-model/)).toBeVisible();
  expect(screen.getAllByText("Подтверждено 0,000000000001 ₽")).toHaveLength(2);
});

it("автор может редактировать и запускать, но не публиковать", async () => {
  identity.permissions = new Set(["topic.read_all", "topic.edit", "knowledge.read"]); setup();
  expect(await screen.findByLabelText("Инструкция для навыка")).not.toHaveAttribute("readonly");
  expect(screen.getByText("Запустить навык")).toBeVisible(); expect(screen.queryByText("Опубликовать черновик")).not.toBeInTheDocument();
});
it("оператор видит отказ в доступе при прямом переходе", async () => {
  identity.permissions = new Set(["topic.read_active"]);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } }); clients.push(client);
  const router = createMemoryRouter([{ path: "/lab/*", element: <LabPage /> }], { initialEntries: ["/lab/skills/topic-researcher"] });
  render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>);
  expect(await screen.findByText("Нет доступа")).toBeVisible(); expect(get).not.toHaveBeenCalled();
});
