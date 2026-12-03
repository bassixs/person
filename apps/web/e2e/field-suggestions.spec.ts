import { expect, test, type Request } from "@playwright/test";

const email = process.env.E2E_EMAIL;
const password = process.env.E2E_PASSWORD;
test.skip(!email || !password, "Задайте E2E_EMAIL и E2E_PASSWORD (редактор, подключён ИИ)");

test("пустое поле: контекст несохранённых правок → варианты → выбор → сохранённый паспорт", async ({ page, baseURL }) => {
  expect(["127.0.0.1", "localhost"]).toContain(new URL(baseURL!).hostname);
  test.setTimeout(120_000);
  await page.goto("/login");
  await page.getByLabel("Рабочий email").fill(email!);
  await page.getByLabel("Пароль").fill(password!);
  await page.getByRole("button", { name: "Войти" }).click();
  await expect(page).toHaveURL(/\/overview/);
  const me = await (await page.request.get("/api/v1/auth/me")).json();
  const created = await page.request.post("/api/v1/personas", {
    headers: { "X-CSRF-Token": me.csrf_token }, data: {
      display_name: `E2E Подсказки ${Date.now()}`, mode: "legend",
      legend_text: "Вымышленная персона. Любит чтение и пешие прогулки.",
    },
  });
  expect(created.ok()).toBeTruthy();
  const persona = await created.json();
  await page.goto(`/personas/${persona.id}`);
  const occupation = page.getByLabel("Род занятий", { exact: true });
  const target = page.getByLabel("Жизненная ситуация", { exact: true });
  const suggestionsPath = `/api/v1/personas/${persona.id}/field-suggestions`;
  const isSuggestionsPost = (request: Request) =>
    request.method() === "POST" && new URL(request.url()).pathname === suggestionsPath;
  const posts: Request[] = [];
  page.on("request", (request) => {
    if (isSuggestionsPost(request)) posts.push(request);
  });
  const responseFor = (generate: boolean) => page.waitForResponse((response) =>
    isSuggestionsPost(response.request()) &&
    new URL(response.url()).searchParams.get("generate") === String(generate),
  );

  await occupation.fill("Библиотекарь");
  await target.click();
  await target.press("Tab");
  await target.fill("Черновая формулировка");
  await target.clear();
  await occupation.focus();
  await target.click();

  const panel = page.getByRole("region", { name: "Варианты ИИ: Жизненная ситуация" });
  const showReady = panel.getByRole("button", { name: "Показать готовые", exact: true });
  await expect(showReady).toBeVisible();
  expect(posts).toHaveLength(0);

  const firstRead = responseFor(false);
  await showReady.click();
  const empty = await firstRead;
  expect(empty.ok()).toBeTruthy();
  expect((await empty.json()).proposals).toEqual([]);
  expect(posts).toEqual([empty.request()]);

  const generated = responseFor(true);
  await panel.getByRole("button", { name: "Предложить варианты", exact: true }).click();
  const response = await generated;
  expect(response.ok()).toBeTruthy();
  const preview = await response.json();
  expect(preview.proposals.length).toBeGreaterThan(0);
  const request = response.request();
  expect(request.headers()["idempotency-key"]).toMatch(
    /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i,
  );
  expect(request.postDataJSON().passport.sections.legend.fields.occupation.value).toBe("Библиотекарь");
  await expect(target).toHaveValue("");

  const secondRead = responseFor(false);
  await showReady.click();
  const matching = await secondRead;
  expect(matching.ok()).toBeTruthy();
  expect((await matching.json()).proposals).toEqual(preview.proposals);
  expect(posts).toEqual([empty.request(), request, matching.request()]);
  await expect(panel.getByRole("button", { name: "Сохранить черновик и выбрать" }).first()).toBeVisible();
  await page.screenshot({ path: "test-results/field-suggestions-desktop.png", fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: "test-results/field-suggestions-mobile.png", fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
  await panel.getByRole("button", { name: "Сохранить черновик и выбрать" }).first().click();
  await expect(target).toHaveValue(preview.proposals[0].proposed_value);
  await page.reload();
  await expect(page.getByLabel("Род занятий", { exact: true })).toHaveValue("Библиотекарь");
  await expect(page.getByLabel("Жизненная ситуация", { exact: true })).toHaveValue(preview.proposals[0].proposed_value);
  const version = await (await page.request.get(`/api/v1/personas/${persona.id}/versions/${persona.draft_version.id}`)).json();
  const selected = version.passport.sections.legend.fields.life_situation;
  expect(selected.source_kind).toBe("ai_suggestion");
  expect(selected.certainty).toBe("hypothesis");
});

test("неизвестный исход подсказки удерживается при обновлении страницы", async ({ page, baseURL }) => {
  test.skip(process.env.E2E_SYNTHETIC_PAYMENT !== "1", "Нужен изолированный имитатор потери ответа");
  expect(["127.0.0.1", "localhost"]).toContain(new URL(baseURL!).hostname);
  await page.goto("/login");
  await page.getByLabel("Рабочий email").fill(email!);
  await page.getByLabel("Пароль").fill(password!);
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page).toHaveURL(/\/overview/);
  const api = "/api/v1";
  const me = await (await page.request.get(api + "/auth/me")).json();
  const created = await page.request.post(api + "/personas", {
    headers: { "X-CSRF-Token": me.csrf_token },
    data: { display_name: "Проверка удержания", mode: "legend", legend_text: "Вымышленная персона. Маркер Потеря ответа." },
  });
  expect(created.status()).toBe(201);
  const persona = await created.json();
  const paid: string[] = [];
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (url.pathname.endsWith("/field-suggestions") && url.searchParams.get("generate") === "true") paid.push(url.href);
  });
  const panel = page.getByRole("region", { name: "Варианты ИИ: Жизненная ситуация" });
  await page.goto("/personas/" + persona.id);
  await page.getByLabel("Жизненная ситуация", { exact: true }).click();
  await panel.getByRole("button", { name: "Предложить варианты" }).click();
  await expect(panel.getByRole("alert")).toContainText("Исход оплаты неизвестен");
  expect(paid).toHaveLength(1);
  await page.reload();
  await page.getByLabel("Жизненная ситуация", { exact: true }).click();
  await expect(panel.getByRole("alert")).toContainText("Исход оплаты неизвестен");
  await expect(panel.getByRole("button", { name: /Предложить варианты|Повторить отправку/ })).toHaveCount(0);
  await panel.getByRole("button", { name: "Показать готовые" }).click();
  await expect(panel.getByText(/Готовых вариантов|пока нет/)).toBeVisible();
  expect(paid).toHaveLength(1);
});
