import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { OperationState, ValidationRun } from "../api/types";
import fixtures from "../demo/fixtures.json";
import { PersonaEditorPage } from "./PersonaEditor";

const auth = vi.hoisted(() => ({ readAll: true }));
vi.mock("../lib/auth", () => ({
  useAuth: () => ({
    me: { id: "editor-1" },
    can: (permission: string) => auth.readAll ? permission === "persona.read_all" : permission === "persona.read_active",
  }),
}));

const path = "/api/v1/personas/persona-1";
const version = {
  id: "version-1", label: "1.0", state: "draft", revision: 1, content_hash: "current-passport",
  passport: fixtures.seed[0].passport,
};
const holdReason = "Запуск удержан до проверки истории.";
const fetchMock = vi.fn<typeof fetch>();
const clients: QueryClient[] = [];
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

function run(status: ValidationRun["status"], state?: OperationState, extra: Partial<ValidationRun> = {}): ValidationRun {
  return {
    id: "run-1", kind: "check", version_id: version.id, content_hash: version.content_hash, status,
    model: null, summary: null, critical_count: 0, warning_count: 0, info_count: 0, error: null,
    started_by: null, created_at: "2026-11-25T12:00:00Z", finished_at: null, issues: [], is_current: true,
    ...(state && { operation: {
      id: "op-1", parent_id: null, kind: "validation", state, revision: 1, attempt: 0, max_attempts: 3,
      queued_at: null, next_attempt_at: null, reason_code: state === "held" ? "legacy_held" : null,
      message: state === "held" ? holdReason : null, can_authorize_retry: false,
    } }),
    ...extra,
  };
}

function setup(response: ValidationRun[] | Promise<ValidationRun[]>, canEdit = true, initialPath = "/personas/persona-1?view=passport") {
  fetchMock.mockImplementation(async (url, options) => {
    if (options?.method === "POST") return json({ error: { code: "test_denied", message: "Fixture" } }, 403);
    switch (url) {
      case path: return json({
        id: "persona-1", display_name: "Тестовая личность", status: "draft", versions: [version],
        draft_version: version, source_materials: [], pending_proposals: 0, ai_configured: true,
        capabilities: { can_edit: canEdit, can_activate: false, can_create_version: false },
      });
      case "/api/v1/personas/schema": return json(fixtures.schema);
      case path + "/versions/version-1": return json(version);
      case path + "/validations": return json(await response);
      case path + "/consistency": return json({ status: "unavailable" });
      default: throw new Error("Unexpected request: " + url);
    }
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 60_000, refetchOnWindowFocus: false } } });
  clients.push(client);
  const router = createMemoryRouter([
    { path: "/personas/:id", element: <PersonaEditorPage /> },
    { path: "/personas", element: <p>Каталог</p> },
  ], { initialEntries: [initialPath] });
  return render(<QueryClientProvider client={client}><RouterProvider router={router} /></QueryClientProvider>);
}

const validationReads = () => fetchMock.mock.calls.filter(([url, options]) => url === path + "/validations" && options?.method === "GET");
const writes = () => fetchMock.mock.calls.filter(([, options]) => options?.method !== "GET");
const advancePoll = () => act(async () => { await vi.advanceTimersByTimeAsync(4500); });

beforeEach(() => {
  fetchMock.mockReset();
  auth.readAll = true;
  sessionStorage.clear();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("показывает held и причину даже после загрузки с пустым кэшем, без опроса и запуска", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  const response = [run("queued", "held")];
  const first = setup(response);
  for (let load = 0; load < 2; load++) {
    const button = await screen.findByRole("button", { name: "Приостановлено" });
    expect(button).toBeDisabled();
    expect(button).toHaveAccessibleDescription(holdReason);
    expect(screen.getAllByText(holdReason)).toHaveLength(2);
    expect(screen.queryByRole("button", { name: "Проверка идёт…" })).not.toBeInTheDocument();
    fireEvent.click(button);
    await advancePoll();
    expect(validationReads()).toHaveLength(load + 1);
    expect(writes()).toHaveLength(0);
    if (load === 0) {
      first.unmount();
      setup(response);
    }
  }
});

it("не отправляет запуск, пока после открытия карточки загружается статус", async () => {
  let finish!: (response: ValidationRun[]) => void;
  setup(new Promise((resolve) => { finish = resolve; }));
  await screen.findByLabelText("Развёрнутое описание раздела");
  const button = screen.getByRole("button", { name: "Проверить" });
  expect(button).toBeDisabled();
  fireEvent.click(button);
  expect(writes()).toHaveLength(0);

  finish([run("queued", "held")]);
  expect(await screen.findByRole("button", { name: "Приостановлено" })).toBeDisabled();
  expect(writes()).toHaveLength(0);
});

it.each([
  ["queued", "queued", "В очереди", true, true],
  ["running", "running", "Выполняется", true, true],
  ["queued", "retry", "Следующая попытка", true, true],
  ["failed", "unknown", "Исход оплаты неизвестен", true, false],
  ["queued", "done", "Проверить", false, false],
  ["running", "failed", "Проверить", false, false],
  ["queued", undefined, "Проверка идёт…", true, true],
  ["running", undefined, "Проверка идёт…", true, true],
  ["done", undefined, "Проверить", false, false],
] as const)("состояние %s / %s: верхнее действие %s", async (status, state, label, disabled, polls) => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  setup([run(status, state)]);
  await screen.findByRole("heading", { name: "Тестовая личность" });
  if (label === "Проверить") await screen.findByText(state === "done" ? "Завершено" : state === "failed" ? "Ошибка выполнения" : "Противоречий не найдено");
  const button = await screen.findByTitle("Проверить весь паспорт на противоречия (в фоне)");
  await waitFor(() => expect(button).toHaveAccessibleName(label));
  if (disabled) {
    expect(button).toBeDisabled();
    fireEvent.click(button);
  } else expect(button).toBeEnabled();
  await advancePoll();
  expect(validationReads().length > 1).toBe(polls);
  expect(writes()).toHaveLength(0);
});

it("позволяет редактору явно запускать обычную проверку после завершения", async () => {
  setup([run("done", "done")]);
  await screen.findByText("Завершено");
  expect(writes()).toHaveLength(0);
  const button = screen.getByRole("button", { name: "Проверить" });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  await waitFor(() => expect(writes()).toHaveLength(1));
  const [[url, options]] = writes();
  expect(url).toBe(path + "/validations");
  expect(options?.body).toBe(JSON.stringify({ kind: "check" }));
  expect(new Headers(options?.headers).get("Idempotency-Key")).toBeTruthy();
});

it("оставляет причину удержания сотруднику с правом чтения без действия запуска", async () => {
  setup([run("running", "held")], false);
  expect(await screen.findByText("Приостановлено. " + holdReason)).toBeVisible();
  expect(screen.queryByRole("button", { name: /Приостановлено|^Проверить/ })).not.toBeInTheDocument();
  expect(writes()).toHaveLength(0);
});

it("не читает операции для сотрудника без persona.read_all", async () => {
  auth.readAll = false;
  setup([run("running", "held")], false);
  await screen.findByLabelText("Развёрнутое описание раздела");
  expect(validationReads()).toHaveLength(0);
  expect(screen.queryByRole("button", { name: /Приостановлено|^Проверить/ })).not.toBeInTheDocument();
});

it("не выдаёт финальную или прошлую проверку за обычную проверку текущего содержимого", async () => {
  setup([
    run("queued", "held", { kind: "final" }),
    run("queued", "held", { content_hash: "previous-passport", is_current: false }),
    run("done", "done"),
  ]);
  const button = await screen.findByRole("button", { name: "Проверить" });
  await screen.findByText(holdReason);
  expect(button).toBeEnabled();
});

it("сохраняет несохранённый ввод при обновлении статуса и отмене ухода с паспорта", async () => {
  setup([run("queued", "held")]);
  const input = await screen.findByLabelText("Развёрнутое описание раздела");
  fireEvent.change(input, { target: { value: "Правка в черновике" } });
  fireEvent.click(await screen.findByRole("button", { name: "Обновить статус" }));
  fireEvent.click(screen.getByRole("link", { name: "К каталогу" }));
  fireEvent.click(await screen.findByRole("button", { name: "Остаться" }));
  expect(input).toHaveValue("Правка в черновике");
  expect(writes()).toHaveLength(0);
});
it("сохраняет поздний ввод при завершении отправленной редакции", async () => {
  let finish: ((response: Response) => void) | undefined;
  setup([]);
  const original = fetchMock.getMockImplementation()!;
  fetchMock.mockImplementation((url, options) => {
    if (options?.method === "PUT") return new Promise<Response>((resolve) => { finish = resolve; });
    return original(url, options);
  });
  const field = await screen.findByLabelText("Развёрнутое описание раздела");
  fireEvent.change(field, { target: { value: "Сохранённый текст" } });
  fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(finish).toBeDefined());
  fireEvent.change(field, { target: { value: "Более поздняя правка" } });
  expect(screen.getByRole("combobox", { name: "Версия" })).toBeDisabled();
  await act(async () => { finish?.(json({ ...version, revision: 3, passport: { ...version.passport, sections: { ...version.passport.sections, legend: { ...version.passport.sections.legend, narrative: "Сохранённый текст" } } }, updated_at: "2026-01-01T00:00:00Z" })); });
  expect(field).toHaveValue("Более поздняя правка");
  expect(screen.getByText("Есть несохранённые правки")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(writes().filter(([, options]) => options?.method === "PUT")).toHaveLength(2));
  const second = writes().filter(([, options]) => options?.method === "PUT")[1][1];
  expect(JSON.parse(String(second?.body))).toMatchObject({ expected_revision: 3, passport: { sections: { legend: { narrative: "Более поздняя правка" } } } });
});

it("показывает цельный профиль v1, различает неизвестное и 3 и сохраняет общий черновик при 409", async () => {
  setup([], true, "/personas/persona-1");
  const original = fetchMock.getMockImplementation()!;
  fetchMock.mockImplementation((url, options) => {
    if (options?.method === "PUT") return Promise.resolve(json({ error: { code: "revision_conflict", message: "Черновик изменился" } }, 409));
    if (url === path + "/lab") return Promise.resolve(json({ runs: [] }));
    if (url === path + "/profile-runs?limit=20") return Promise.resolve(json([]));
    return original(url, options);
  });
  const portrait = await screen.findByLabelText("Текст профиля");
  const trait = screen.getByRole("group", { name: "Прямолинейность" });
  expect(within(trait).getByRole("slider")).toHaveAttribute("aria-valuetext", "Не определено");
  fireEvent.change(within(trait).getByRole("slider"), { target: { value: "3" } });
  fireEvent.change(portrait, { target: { value: "Синтетическое цельное описание" } });
  fireEvent.click(screen.getByRole("button", { name: /Расширенный паспорт/ }));
  fireEvent.change(await screen.findByLabelText("Развёрнутое описание раздела"), { target: { value: "Ручной текст раздела" } });
  fireEvent.click(screen.getByRole("tab", { name: "Цельный профиль" }));
  expect(screen.getByLabelText("Текст профиля")).toHaveValue("Синтетическое цельное описание");
  expect(writes()).toHaveLength(0);
  fireEvent.click(screen.getByRole("button", { name: "Сохранить" }));
  expect(await screen.findByText("Черновик изменился")).toBeVisible();
  expect(screen.getByLabelText("Текст профиля")).toHaveValue("Синтетическое цельное описание");
  expect(within(screen.getByRole("group", { name: "Прямолинейность" })).getByRole("slider")).toHaveValue("3");
  const [[, options]] = writes();
  expect(JSON.parse(String(options?.body))).toMatchObject({ expected_revision: 1, passport: {
    schema_version: 2, portrait: { text: "Синтетическое цельное описание", blocks: [] },
    sections: { legend: { narrative: "Ручной текст раздела" } },
    traits: { directness: { value: 3 }, empathy: { value: null, certainty: "unknown" } },
  } });
});

it("одним действием принимает пару проверок и показывает их отдельные состояния", async () => {
  setup([], true, "/personas/persona-1");
  const original = fetchMock.getMockImplementation()!;
  fetchMock.mockImplementation((url, options) => {
    if (url === path + "/passport-checks") return Promise.resolve(json({
      version_id: version.id, content_hash: version.content_hash, final_run_id: "final", lab_run_id: "lab",
    }, 202));
    if (url === path + "/validations/final") return Promise.resolve(json(run("done", "done", { id: "final", kind: "final", summary: "Финальный отчёт готов" })));
    if (url === path + "/lab/runs/lab") return Promise.resolve(json({ ...run("running", "running", { id: "lab" }), results: [] }));
    if (url === path + "/lab") return Promise.resolve(json({ runs: [] }));
    if (url === path + "/profile-runs?limit=20") return Promise.resolve(json([]));
    if (String(url).startsWith(path + "/activation-check")) return Promise.resolve(json({
      version_id: version.id, content_hash: version.content_hash, blockers: [{ code: "lab_missing", message: "Лабораторный отчёт ещё не получен" }],
    }));
    return original(url, options);
  });
  const check = await screen.findByRole("button", { name: "Проверить паспорт" });
  await waitFor(() => expect(check).toBeEnabled());
  expect(writes()).toHaveLength(0);
  fireEvent.click(check);
  expect(await screen.findByText("Финальный отчёт готов")).toBeVisible();
  expect(screen.getByText("Выполняется")).toBeVisible();
  expect(await screen.findByText("Лабораторный отчёт ещё не получен")).toBeVisible();
  const [[url, options]] = writes();
  expect(url).toBe(path + "/passport-checks");
  expect(JSON.parse(String(options?.body))).toEqual({ version_id: version.id, expected_revision: 1 });
  expect(new Headers(options?.headers).get("Idempotency-Key")).toMatch(/^[a-f0-9-]{36}$/);
  fireEvent.change(screen.getByLabelText("Текст профиля"), { target: { value: "Новая ручная правка" } });
  expect(screen.getAllByText(/Отчёт неактуален/)).toHaveLength(2);
  expect(screen.queryByRole("button", { name: "Проверить паспорт" })).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Сохранить" })).toBeEnabled();
  expect(writes()).toHaveLength(1);
});

it("показывает карточку без панели вкладок и запрашивает предложения только по клику с ключом", async () => {
  setup([], true, "/personas/persona-1");
  const helper = await screen.findByRole("button", { name: "Помощник ИИ" });
  expect(screen.queryByRole("tablist")).not.toBeInTheDocument();
  expect(screen.getAllByRole("slider")).toHaveLength(8);
  fireEvent.click(helper);
  const section = await screen.findByLabelText("Какой раздел проработать?");
  fireEvent.change(section, { target: { value: fixtures.schema.sections[1].key } });
  expect(writes()).toHaveLength(0);
  fireEvent.click(screen.getByRole("button", { name: /Запросить предложения/ }));
  await waitFor(() => expect(writes()).toHaveLength(1));
  const [[url, options]] = writes();
  expect(url).toBe(path + "/proposals/deepen");
  expect(JSON.parse(String(options?.body))).toEqual({ section: fixtures.schema.sections[1].key });
  expect(new Headers(options?.headers).get("Idempotency-Key")).toMatch(/^[a-f0-9-]{36}$/);
});

it("объясняет расхождение, показывает замену и применяет только после подтверждения", async () => {
  const fix = { id: "p1", created_at: "2026-12-18T07:00:00Z", origin: "validation", version_id: version.id, field_path: "legend.occupation",
    edited_value: null, before_value: "Водитель", proposed_value: "Механик", proposed_certainty: "hypothesis", status: "pending",
    base_content_hash: version.content_hash, related_paths: [], rationale: "Расходятся сведения", generator: {} };
  const problem = { id: "issue", severity: "critical" as const, kind: "contradiction" as const, title: "Профессия",
    explanation: "В легенде указан механик", field_paths: ["legend.occupation", "traits.humor"],
    suggestion: "Уточнить профессию", fix_field_path: fix.field_path, fix_value: fix.proposed_value, proposal_id: null };
  setup([run("done", "done", { issues: [problem], critical_count: 1 })], true, "/personas/persona-1");
  const original = fetchMock.getMockImplementation()!;
  fetchMock.mockImplementation((url, opts) => {
    if (url === path + "/lab") return Promise.resolve(json({ runs: [] }));
    if (url === path + "/proposals?status=all") return Promise.resolve(json([fix]));
    if (url === path + "/validations/run-1/issues/issue/propose") return Promise.resolve(json(fix, 201));
    if (url === path + "/proposals/p1/accept") return Promise.resolve(json({}));
    return original(url, opts);
  });
  fireEvent.click(await screen.findByText("Почему это важно"));
  expect(screen.getByText(problem.explanation)).toBeVisible();
  expect(screen.getByRole("button", { name: "Юмор" })).toBeVisible();
  expect(writes()).toHaveLength(0);
  fireEvent.click(screen.getByRole("button", { name: "Показать исправление" }));
  const dialog = within(await screen.findByRole("dialog"));
  const apply = await dialog.findByRole("button", { name: "Применить к черновику" });
  expect(dialog.getByText("Водитель")).toBeVisible();
  expect(dialog.getByText("Механик")).toBeVisible();
  expect(writes()).toHaveLength(1);
  fireEvent.click(apply);
  await waitFor(() => expect(writes()).toHaveLength(2));
  expect(writes()[1][0]).toBe(path + "/proposals/p1/accept");
  expect(JSON.parse(String(writes()[1][1]?.body))).toEqual({ expected_revision: 1 });
});

it("не дублирует описание, показывает проблему у поля и отправляет только выбранную замену", async () => {
  const text = "Работает в мастерской.";
  const issues = ["occupation", "geography"].map(id => ({
    id, severity: "warning" as const, kind: "contradiction" as const, title: "Уточнить " + id,
    explanation: "Нет данных", field_paths: ["legend." + id], suggestion: "Исправить",
    fix_field_path: "legend." + id, fix_value: "Возможно " + id, proposal_id: null,
  }));
  setup([run("done", "done", { issues, warning_count: 2 })], true, "/personas/persona-1");
  const original = fetchMock.getMockImplementation()!;
  const passport = structuredClone(version.passport);
  for (const id of ["occupation", "geography"]) Object.assign(
    passport.sections.legend.fields, { [id]: { value: id, source_kind: "ai_suggestion", certainty: "defined", dependencies: [] } });
  const endpoint = path + "/validations/run-1/apply-fixes";
  fetchMock.mockImplementation(async (url, opts) => {
    if (url === path) return json({ ...await (await original(url, opts)).json(), source_materials: [{ kind: "original_legend", content: text }] });
    if (url === path + "/versions/version-1") return json({ ...version, passport: { ...passport,
      schema_version: 2, portrait: { text, blocks: [{ start: 0, end: text.length, kind: "editor", paths: [] }] } } });
    if (url === path + "/lab") return json({ runs: [] });
    if (url === endpoint) return json({ applied: 1 });
    return original(url, opts);
  });
  fireEvent.click(await screen.findByRole("button", { name: "Исправить · 2" }));
  const dialog = within(await screen.findByRole("dialog"));
  fireEvent.click(dialog.getAllByRole("checkbox")[0]);
  expect(writes()).toHaveLength(0);
  fireEvent.click(dialog.getByRole("button", { name: "Применить выбранное · 1" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(writes()).toHaveLength(1);
  expect(JSON.parse(String(writes()[0][1]?.body))).toEqual({ expected_revision: 1, issue_ids: ["geography"] });
  expect(screen.getAllByText(text)).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: /Расширенный паспорт/ }));
  const field = within(document.getElementById("passport-field-legend.occupation")!);
  expect(field.getByText("Уточнить occupation")).toBeVisible();
  expect(field.getByText("Сведения о поле")).toBeVisible();
});

it("уточняет только выбранные статусы без замены текста и скрывает прежние замечания", async () => {
  const issue = { id: "unclear", severity: "warning" as const, kind: "unspecified" as const, title: "Биография дополнена",
    explanation: "Нет данных", field_paths: ["legend.geography", "legend.occupation", "legend.age_range", "limits.provenance_notes"],
    suggestion: null, fix_field_path: null, fix_value: null, proposal_id: null };
  setup([run("done", "done", { issues: [issue], warning_count: 1 })]);
  const original = fetchMock.getMockImplementation()!;
  const passport = structuredClone(version.passport);
  const city = { value: "Калуга", source_kind: "editor", certainty: "defined", editor_approved: true, dependencies: [] };
  const occupation = { ...city, value: "Механик", source_kind: "ai_suggestion" };
  Object.assign(passport.sections.legend.fields, { geography: city, occupation, age_range: { ...city, source_kind: "original_legend" } });
  Object.assign(passport.sections.limits.fields, { provenance_notes: { ...city, certainty: "hypothesis" } });
  fetchMock.mockImplementation(async (url, opts) => {
    if (url === path + "/versions/version-1") return opts?.method === "PUT"
      ? json({ ...version, ...JSON.parse(String(opts.body)), revision: 2, content_hash: "updated" })
      : json({ ...version, passport });
    return original(url, opts);
  });
  expect(await screen.findByText("Противоречий не найдено")).toBeVisible();
  expect(screen.getByText("Выбрать гипотезы")).not.toBeVisible();
  fireEvent.click(screen.getByText(/Наблюдения без противоречий/));
  fireEvent.click(await screen.findByRole("button", { name: "Выбрать гипотезы" }));
  const dialog = within(await screen.findByRole("dialog"));
  const choices = dialog.getAllByRole("checkbox");
  expect(choices).toHaveLength(2);
  expect(choices[0]).not.toBeChecked();
  fireEvent.click(choices[0]);
  fireEvent.click(dialog.getByRole("button", { name: "Отметить как гипотезы · 1" }));
  expect(screen.queryByText(issue.title)).not.toBeInTheDocument();
  expect(writes()).toHaveLength(0);
  fireEvent.click(screen.getByTitle("Ctrl+S"));
  await waitFor(() => expect(writes()).toHaveLength(1));
  expect(writes()[0][1]?.method).toBe("PUT");
  const fields = JSON.parse(String(writes()[0][1]?.body)).passport.sections.legend.fields;
  expect(fields.geography).toEqual({ ...city, certainty: "hypothesis", editor_approved: false });
  expect(fields.occupation).toEqual(occupation);
  expect(await screen.findByText(/Отчёт относится к прежнему тексту/)).toBeVisible();
  expect(screen.queryByText(issue.title)).not.toBeInTheDocument();
});
