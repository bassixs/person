import { expect, test, type Page, type Route } from "@playwright/test";

const email = process.env.E2E_EMAIL;
const password = process.env.E2E_PASSWORD;
test.skip(!email || !password, "Задайте E2E_EMAIL и E2E_PASSWORD для тестового редактора");

const internalDetail = "private host, request identifier and internal details";
const missingId = "00000000-0000-0000-0000-000000000001";

async function login(page: Page) {
  await page.goto("/login");
  await page.getByLabel("Рабочий email").fill(email!);
  await page.getByLabel("Пароль").fill(password!);
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page).toHaveURL(/\/overview$/);
  const me = await (await page.request.get("/api/v1/auth/me")).json();
  return { "X-CSRF-Token": me.csrf_token as string };
}

async function createPersona(page: Page) {
  const headers = await login(page);
  const created = await page.request.post("/api/v1/personas", {
    headers, data: { display_name: "FE-002 " + crypto.randomUUID(), mode: "manual" },
  });
  expect(created.ok()).toBeTruthy();
  const persona = await created.json();
  return {
    headers,
    path: "/personas/" + persona.id,
    versionUrl: "/api/v1/personas/" + persona.id + "/versions/" + persona.draft_version.id,
  };
}

async function respondWithError(route: Route, status: number) {
  await route.fulfill({ status, json: { error: { code: "test_error", message: internalDetail } } });
}

test("ошибка схемы паспорта показывает отказ в доступе и позволяет повторить запрос", async ({ page }, info) => {
  const { path } = await createPersona(page);
  const schema = "**/api/v1/personas/schema";
  let reject = true;
  await page.route(schema, (route) => reject ? respondWithError(route, 403) : route.continue());
  await page.goto(path);
  const error = page.getByRole("alert").filter({ hasText: "Не удалось загрузить схему паспорта" });
  await expect(error).toContainText("У вас нет доступа");
  await expect(page.getByText(internalDetail)).toHaveCount(0);
  await page.screenshot({ path: info.outputPath("FE-002-schema-forbidden.png") });

  reject = false;
  await error.getByRole("button", { name: "Повторить" }).click();
  await expect(error).toHaveCount(0);
  await expect(page.getByLabel("Развёрнутое описание раздела")).toBeEditable();
});

test("сетевой сбой версии паспорта завершается ошибкой и восстанавливается без перезагрузки", async ({ page }, info) => {
  const { path, versionUrl } = await createPersona(page);
  let offline = true;
  await page.route("**" + versionUrl, (route) => offline ? route.abort("failed") : route.continue());
  await page.goto(path);
  const error = page.getByRole("alert").filter({ hasText: "Не удалось загрузить версию паспорта" });
  await expect(error).toContainText("Проверьте подключение к сети", { timeout: 12_000 });
  await expect(page.getByRole("status").filter({ hasText: "Загружаем версию паспорта" })).toHaveCount(0);
  await expect(page.getByLabel("Развёрнутое описание раздела")).toHaveCount(0);
  await page.screenshot({ path: info.outputPath("FE-002-passport-network.png") });

  offline = false;
  await error.getByRole("button", { name: "Повторить" }).click();
  await expect(page.getByLabel("Развёрнутое описание раздела")).toBeEditable();
  await expect(error).toHaveCount(0);
});

test("ошибка новой версии досье скрывает предыдущую, повтор загружает выбранную", async ({ page }, info) => {
  const headers = await login(page);
  const created = await page.request.post("/api/v1/topics", {
    headers, data: { title: "FE-002 " + crypto.randomUUID() },
  });
  expect(created.ok()).toBeTruthy();
  const topic = await created.json();
  const base = "/api/v1/topics/" + topic.id;
  const activeId = topic.draft_version.id;
  const write = async (id: string, summary: string) => {
    const url = base + "/versions/" + id;
    const v = await (await page.request.get(url)).json();
    expect((await page.request.put(url, {
      headers, data: { expected_revision: v.revision, dossier: { ...v.dossier, summary } },
    })).ok()).toBeTruthy();
  };
  await write(activeId, "Действующая версия");
  expect((await page.request.post(base + "/activate", { headers, data: { version_id: activeId } })).ok()).toBeTruthy();
  const draft = await page.request.post(base + "/versions", { headers });
  expect(draft.ok()).toBeTruthy();
  const draftId = (await draft.json()).id;
  await write(draftId, "Текст черновика");

  let reject = true;
  let release!: () => void;
  const delay = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**" + base + "/versions/" + activeId, async (route) => {
    await delay;
    return reject ? respondWithError(route, 500) : route.continue();
  });
  await page.goto("/context/topics/" + topic.id);
  const input = page.locator("textarea").first();
  await expect(input).toHaveValue("Текст черновика");
  await page.getByRole("button", { name: /^v1\.0/ }).click();
  try {
    await expect(page.getByRole("status").filter({ hasText: "Загружаем версию досье" })).toBeVisible();
    await expect(input).toHaveCount(0);
  } finally {
    release();
  }
  const error = page.getByRole("alert").filter({ hasText: "Не удалось загрузить версию досье" });
  await expect(error).toContainText("Сервис временно недоступен", { timeout: 12_000 });
  await expect(page.getByText(internalDetail)).toHaveCount(0);
  await expect(input).toHaveCount(0);
  await page.screenshot({ path: info.outputPath("FE-002-topic-server.png") });

  reject = false;
  await error.getByRole("button", { name: "Повторить" }).click();
  await expect(input).toHaveValue("Действующая версия");
  await expect(error).toHaveCount(0);

  // Switching back renders the cached draft while its fresh GET is still in flight.
  const draftReload = page.waitForResponse((r) =>
    r.request().method() === "GET" && new URL(r.url()).pathname === base + "/versions/" + draftId && r.ok());
  await page.getByRole("button", { name: /^v1\.1/ }).click();
  await (await draftReload).finished();
  await expect(input).toHaveValue("Текст черновика");
  await input.fill("Несохранённый текст досье");
  let offline = true;
  await page.route("**" + base + "/versions/" + draftId, (route) => offline ? route.abort("failed") : route.continue());
  await page.evaluate(async () => {
    window.dispatchEvent(new Event("offline"));
    await new Promise((resolve) => setTimeout(resolve, 0));
    window.dispatchEvent(new Event("online"));
  });
  await expect(error).toContainText("Проверьте подключение к сети", { timeout: 12_000 });
  await expect(input).toHaveValue("Несохранённый текст досье");

  offline = false;
  await error.getByRole("button", { name: "Повторить" }).click();
  await expect(error).toHaveCount(0);
  await expect(input).toHaveValue("Несохранённый текст досье");
  await page.getByRole("link", { name: "Все темы" }).click();
  await page.getByRole("dialog", { name: "Несохранённые правки" }).getByRole("button", { name: "Остаться" }).click();
  await expect(input).toHaveValue("Несохранённый текст досье");
});

test("несуществующая карточка показывает 404, пустая схема показывает пустое состояние", async ({ page }) => {
  const { path } = await createPersona(page);
  await page.goto("/context/topics/" + missingId);
  await expect(page.getByRole("alert").filter({ hasText: "Не удалось загрузить карточку темы" }))
    .toContainText("Данные не найдены");
  await page.goto("/personas/" + missingId);
  await expect(page.getByRole("alert").filter({ hasText: "Не удалось загрузить карточку личности" }))
    .toContainText("Данные не найдены");

  await page.route("**/api/v1/personas/schema", (route) => route.fulfill({ json: { sections: [] } }));
  await page.goto(path);
  await expect(page.getByRole("heading", { name: "Схема паспорта отсутствует" })).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
});

test("сбой повторной загрузки сохраняет ввод паспорта и защиту перехода", async ({ page }) => {
  const { headers, path, versionUrl } = await createPersona(page);
  await page.goto(path);
  const input = page.getByLabel("Развёрнутое описание раздела");
  await input.fill("Сохранённый паспорт");
  await page.getByRole("button", { name: "Сохранить", exact: true }).click();
  await expect(page.getByText(/^Сохранено/)).toBeVisible();
  await page.reload();
  await expect(input).toHaveValue("Сохранённый паспорт");

  await input.fill("Мои несохранённые правки");
  const v = await (await page.request.get(versionUrl)).json();
  v.passport.sections.legend.narrative = "Правки другого редактора";
  expect((await page.request.put(versionUrl, {
    headers, data: { expected_revision: v.revision, passport: v.passport },
  })).ok()).toBeTruthy();

  await page.getByRole("button", { name: "Сохранить", exact: true }).click();
  let offline = true;
  await page.route("**" + versionUrl, (route) => {
    return offline && route.request().method() === "GET" ? route.abort("failed") : route.continue();
  });
  await page.getByRole("button", { name: "Загрузить актуальную версию" }).click();
  const error = page.getByRole("alert").filter({ hasText: "Не удалось загрузить версию паспорта" });
  await expect(error).toBeVisible({ timeout: 12_000 });
  await expect(input).toHaveValue("Мои несохранённые правки");
  await page.getByRole("link", { name: "К каталогу" }).click();
  const leave = page.getByRole("dialog", { name: "Несохранённые правки" });
  await leave.getByRole("button", { name: "Остаться" }).click();
  await expect(input).toHaveValue("Мои несохранённые правки");

  offline = false;
  await error.getByRole("button", { name: "Повторить" }).click();
  await expect(error).toHaveCount(0);
  await expect(input).toHaveValue("Мои несохранённые правки");
  await page.getByRole("link", { name: "К каталогу" }).click();
  await leave.getByRole("button", { name: "Уйти без сохранения" }).click();
  await expect(page).toHaveURL(/\/personas$/);
});

test("отмена выхода сохраняет сессию и позволяет сохранить черновик", async ({ page }) => {
  const { path, versionUrl } = await createPersona(page);
  await page.goto(path);
  const input = page.getByLabel("Развёрнутое описание раздела");
  await input.fill("Черновик перед подтверждением выхода");
  const logout: string[] = [];
  page.on("request", (request) => {
    if (new URL(request.url()).pathname === "/api/v1/auth/logout" && request.method() === "POST") logout.push(request.url());
  });
  const chooseLogout = async () => {
    await page.getByRole("button", { name: "Меню пользователя" }).click();
    await page.getByRole("menuitem", { name: "Выйти", exact: true }).click();
  };
  await chooseLogout();
  const confirm = page.getByRole("dialog", { name: "Несохранённые правки" });
  await expect(confirm).toBeVisible();
  expect(logout).toEqual([]);
  await confirm.getByRole("button", { name: "Остаться" }).click();
  await expect(page).toHaveURL(new RegExp(path + "$"));
  await expect(input).toHaveValue("Черновик перед подтверждением выхода");
  expect((await page.request.get("/api/v1/auth/me")).status()).toBe(200);
  await page.getByRole("button", { name: "Сохранить", exact: true }).click();
  await expect(page.getByText(/^Сохранено/).first()).toBeVisible();
  const version = await (await page.request.get(versionUrl)).json();
  expect(version.passport.sections.legend.narrative).toBe("Черновик перед подтверждением выхода");
  expect(logout).toEqual([]);

  await chooseLogout();
  await expect(page).toHaveURL(/\/login$/);
  expect(logout).toHaveLength(1);
  expect((await page.request.get("/api/v1/auth/me")).status()).toBe(401);
  await page.getByLabel("Рабочий email").fill(email!);
  await page.getByLabel("Пароль").fill(password!);
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page).toHaveURL(/\/overview$/);
  expect(logout).toHaveLength(1);
});
