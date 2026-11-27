import { expect, test, type APIRequestContext, type Page } from "@playwright/test";

const editor = process.env.E2E_EMAIL;
const password = process.env.E2E_PASSWORD;
const accounts = {
  author: process.env.E2E_AUTHOR_EMAIL,
  operator: process.env.E2E_OPERATOR_EMAIL,
  admin: process.env.E2E_ADMIN_EMAIL,
  combined: process.env.E2E_COMBINED_EMAIL,
};
test.skip(!editor || !password || Object.values(accounts).some((address) => !address),
  "Задайте реквизиты синтетических редактора, автора, оператора, администратора и сотрудника с двумя ролями");

async function login(page: Page, email = editor) {
  await page.goto("/login");
  await page.getByLabel("Рабочий email").fill(email!);
  await page.getByLabel("Пароль").fill(password!);
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page).toHaveURL(/\/overview$/);
}

async function editorHeaders(request: APIRequestContext) {
  const login = await request.post("/api/v1/auth/login", { data: { email: editor, password } });
  expect(login.ok()).toBeTruthy();
  return { "X-CSRF-Token": (await login.json()).csrf_token as string };
}

async function fixtures(request: APIRequestContext, activateTopic = false) {
  const headers = await editorHeaders(request);
  const suffix = crypto.randomUUID().slice(0, 8);
  const personaResponse = await request.post("/api/v1/personas", {
    headers, data: { display_name: "Персона FE-003 " + suffix, mode: "manual" },
  });
  expect(personaResponse.ok()).toBeTruthy();
  const persona = await personaResponse.json();
  const topicResponse = await request.post("/api/v1/topics", {
    headers, data: { title: "Тема FE-003 " + suffix },
  });
  expect(topicResponse.ok()).toBeTruthy();
  const topic = await topicResponse.json();
  const topicApi = "/api/v1/topics/" + topic.id;
  const versionUrl = topicApi + "/versions/" + topic.draft_version.id;
  const current = await (await request.get(versionUrl)).json();
  const saved = await request.put(versionUrl, {
    headers, data: { expected_revision: current.revision, dossier: { ...current.dossier, summary: "Материалы тестовой темы" } },
  });
  expect(saved.ok()).toBeTruthy();
  if (activateTopic) {
    const response = await request.post(topicApi + "/activate", {
      headers, data: { version_id: topic.draft_version.id },
    });
    expect(response.ok()).toBeTruthy();
  }
  return { headers, topic, topicApi, topicPath: "/context/topics/" + topic.id, persona };
}

test.describe("Пустой обзор на отдельном стенде", () => {
  const emptyBaseURL = process.env.E2E_EMPTY_BASE_URL;
  // Both the browser and the API request fixture must use the empty stack.
  test.use({ baseURL: emptyBaseURL });

  test("обзор пустого стенда показывает настоящие нули и статус заданий", async ({ page, request }, info) => {
    if (!emptyBaseURL) {
      throw new Error("Задайте E2E_EMPTY_BASE_URL для отдельного стенда с пустой БД (см. e2e/README.md).");
    }
    const sharedBaseURL = process.env.E2E_BASE_URL ?? "http://localhost:5173";
    if (new URL(emptyBaseURL).origin === new URL(sharedBaseURL).origin) {
      throw new Error("E2E_EMPTY_BASE_URL должен указывать на отдельный стенд.");
    }
    await login(page);
    await editorHeaders(request);
    const topics = await (await request.get("/api/v1/topics?page_size=1")).json();
    const monitored = await (await request.get("/api/v1/monitoring/overview")).json();
    const overview = await (await request.get("/api/v1/overview")).json();
    expect(topics.total).toBe(0);
    expect(monitored.topics).toHaveLength(0);
    expect(overview.personas.with_active_version).toBe(0);
    await expect(page.getByRole("group", { name: "Персоны с активной версией" })).toContainText("0");
    await expect(page.getByRole("group", { name: "Темы", exact: true })).toContainText("Каталог тем пока пуст");
    await expect(page.getByRole("group", { name: "Мониторинг" })).toContainText("Расписание тем пока не настроено");
    await expect(page.getByRole("group", { name: "Задания" })).toContainText("В разработке");
    await expect(page.getByText("Черновиков пока нет.")).toBeVisible();
    await page.screenshot({ path: info.outputPath("FE-003-overview-empty.png"), fullPage: true });
  });
});

test("обзор редактора показывает темы, черновики и включённый мониторинг из API", async ({ page, request }, info) => {
  const { headers, topicApi, persona } = await fixtures(request, true);
  const added = await request.post("/api/v1/sources", {
    headers, data: { name: "Учебный источник FE-003", url: "https://example.org/feed", access_method: "rss" },
  });
  expect(added.ok()).toBeTruthy();
  const source = await added.json();
  expect((await request.put(topicApi + "/monitoring", {
    headers, data: { enabled: true, frequency: "weekly", source_ids: [source.id] },
  })).ok()).toBeTruthy();

  await login(page);
  const topics = await (await request.get("/api/v1/topics?page_size=1")).json();
  const monitoring = await (await request.get("/api/v1/monitoring/overview")).json();
  await expect(page.getByRole("group", { name: "Темы", exact: true })).toContainText(String(topics.total));
  await expect(page.getByRole("group", { name: "Мониторинг" })).toContainText(String(monitoring.topics.length));
  await expect(page.getByRole("link", { name: new RegExp(persona.display_name) })).toBeVisible();
  await expect(page.getByText("проверка не запускалась")).toHaveCount(0);
  await page.screenshot({ path: info.outputPath("FE-003-overview-editor.png"), fullPage: true });

  await page.goto("/context/sources");
  await expect(page.getByRole("button", { name: "Источник", exact: true })).toBeVisible();
  await page.goto(topicApi.replace("/api/v1/topics/", "/context/topics/") + "?tab=monitoring");
  await expect(page.getByRole("button", { name: "Запустить сейчас" })).toBeVisible();
  await page.goto("/settings/users");
  await expect(page.getByRole("heading", { name: "Нет доступа" })).toBeVisible();
  await expect((await page.request.get("/api/v1/users")).status()).toBe(403);
});

test("ошибка темы в обзоре не превращается в ноль и допускает повтор", async ({ page }, info) => {
  let broken = true;
  await page.route("**/api/v1/topics?page_size=1", (route) => broken
    ? route.fulfill({ status: 500, json: { error: { message: "internal sentinel" } } })
    : route.continue());
  await login(page);
  const error = page.getByRole("alert").filter({ hasText: "Не удалось загрузить темы" });
  await expect(error).toBeVisible({ timeout: 12_000 });
  await expect(page.getByRole("group", { name: "Темы", exact: true })).toHaveCount(0);
  await expect(page.getByRole("group", { name: "Мониторинг" })).toBeVisible();
  await expect(page.getByText("internal sentinel")).toHaveCount(0);
  await page.screenshot({ path: info.outputPath("FE-003-overview-error.png"), fullPage: true });
  broken = false;
  await error.getByRole("button", { name: "Повторить" }).click();
  await expect(page.getByRole("group", { name: "Темы", exact: true })).toBeVisible();
  await expect(error).toHaveCount(0);
});

test("оператор видит утверждённую тему и получает отказ по прямым ссылкам", async ({ page, request }, info) => {
  const { topicPath } = await fixtures(request, true);
  await login(page, accounts.operator);
  await expect(page.getByRole("group", { name: "Темы", exact: true })).toBeVisible();
  for (const name of ["Черновики", "На согласовании", "Мониторинг"]) {
    await expect(page.getByRole("group", { name, exact: true })).toHaveCount(0);
  }
  for (const path of ["/context/knowledge", "/context/sources", "/context/monitoring", "/settings/audit", "/personas?scope=pending"]) {
    await page.goto(path);
    await expect(page.getByRole("heading", { name: "Нет доступа" })).toBeVisible();
  }
  await page.goto(topicPath + "?tab=materials");
  await expect(page.getByRole("heading", { name: "Нет доступа" })).toBeVisible();
  const tabs = page.getByRole("navigation", { name: "Разделы темы" });
  await expect(tabs.getByRole("button")).toHaveText(["Досье", /Утверждения/]);
  await expect(page.getByRole("link", { name: "Источники", exact: true })).toHaveCount(0);
  await expect((await page.request.get("/api/v1/knowledge")).status()).toBe(403);
  await page.screenshot({ path: info.outputPath("FE-003-operator-denied.png"), fullPage: true });
  await tabs.getByRole("button", { name: "Досье", exact: true }).click();
  await expect(page.locator("textarea").first()).toBeDisabled();
  await expect(page.getByRole("button", { name: "Утвердить", exact: true })).toHaveCount(0);
});

for (const role of ["author", "admin", "combined"] as const) {
  test("права на редактирование, материалы, мониторинг и настройки · " + role, async ({ page, request }) => {
    const { topicPath, persona } = await fixtures(request);
    await login(page, accounts[role]);
    await page.goto(topicPath);
    const canEdit = role !== "admin";
    const canApprove = role === "combined";
    const canAdmin = role !== "author";
    const dossier = page.locator("textarea").first();
    await expect(dossier).toHaveValue("Материалы тестовой темы");
    if (canEdit) await expect(dossier).toBeEditable();
    else await expect(dossier).toBeDisabled();
    await expect(page.getByRole("button", { name: "Утвердить", exact: true })).toHaveCount(canApprove ? 1 : 0);
    const subnav = page.getByRole("navigation", { name: "Подразделы" });
    for (const name of ["Темы", "База знаний", "Источники", "Мониторинг"]) {
      await expect(subnav.getByRole("link", { name, exact: true })).toBeVisible();
    }

    await page.goto(topicPath + "?tab=materials");
    await expect(page.getByRole("button", { name: "Материал", exact: true })).toHaveCount(canEdit ? 1 : 0);
    await page.goto("/context/sources");
    await expect(page.getByRole("heading", { name: "Контекст", exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Источник", exact: true })).toHaveCount(canApprove ? 1 : 0);
    await page.goto(topicPath + "?tab=monitoring");
    await expect(page.getByRole("heading", { name: "Мониторинг темы" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Запустить сейчас" })).toHaveCount(canApprove ? 1 : 0);

    await page.goto("/personas/" + persona.id);
    const passport = page.getByLabel("Развёрнутое описание раздела");
    if (canEdit) await expect(passport).toBeEditable();
    else await expect(passport).toHaveAttribute("readonly", "");
    await expect(page.getByRole("button", { name: "Активировать", exact: true })).toHaveCount(canApprove ? 1 : 0);
    await page.goto("/settings/profile");
    await expect(subnav.getByRole("link", { name: "Сотрудники и роли" })).toHaveCount(canAdmin ? 1 : 0);
    await expect(subnav.getByRole("link", { name: "Аудит", exact: true })).toHaveCount(canAdmin ? 1 : 0);
    await page.goto("/settings/users");
    if (!canAdmin) await expect(page.getByRole("heading", { name: "Нет доступа" })).toBeVisible();
    expect((await page.request.get("/api/v1/users")).status()).toBe(canAdmin ? 200 : 403);

    // A configured integration exposes the action only to users with diagnostic permission.
    await page.route("**/api/v1/integrations/status", async (route) => {
      const response = await route.fetch();
      const data = (await response.json()) as { name: string; status: string }[];
      await route.fulfill({ response, json: data.map((item) => item.name === "max" ? { ...item, status: "configured" } : item) });
    });
    await page.goto("/settings/integrations");
    for (const title of ["MAX-бот", "Фоновые задачи"]) {
      const row = page.getByRole("listitem").filter({ has: page.getByText(title, { exact: true }) });
      await expect(row.getByText("Настроено, не проверено", { exact: true })).toBeVisible();
      await expect(row.getByRole("button", { name: "Проверить соединение" })).toHaveCount(canAdmin ? 1 : 0);
    }
    const diagnostics = page.getByRole("region", { name: "Диагностика очереди" });
    await expect(diagnostics).toHaveCount(canAdmin ? 1 : 0);
    expect((await page.request.get("/api/v1/jobs/status")).status()).toBe(canAdmin ? 200 : 403);
  });
}

test("диалог показывает структурированный блокер активации BE-002", async ({ page, request }) => {
  const { persona } = await fixtures(request);
  await login(page);
  await page.route("**/api/v1/personas/" + persona.id + "/activation-check?*", (route) => route.fulfill({
    json: { version_id: persona.draft_version.id, content_hash: persona.draft_version.content_hash, can_activate_by_role: true, blockers: [] },
  }));
  const message = "Личность в архиве: сначала верните её из архива";
  await page.route("**/api/v1/personas/" + persona.id + "/activate", (route) => route.fulfill({
    status: 409,
    json: { error: { code: "activation_blocked", message: "Активация заблокирована", details: [{ code: "persona_archived", message }] } },
  }));
  await page.goto("/personas/" + persona.id);
  await page.getByRole("button", { name: "Активировать", exact: true }).click();
  const dialog = page.getByRole("dialog");
  const activate = dialog.getByRole("button", { name: "Активировать", exact: true });
  await activate.click();
  await expect(dialog.getByText(message)).toBeVisible();
  await expect(activate).toBeDisabled();
});
