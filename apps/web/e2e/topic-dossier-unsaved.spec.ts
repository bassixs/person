import { expect, test, type Page } from "@playwright/test";

const email = process.env.E2E_EMAIL;
const password = process.env.E2E_PASSWORD;
test.skip(!email || !password, "Задайте E2E_EMAIL и E2E_PASSWORD для тестового редактора");

async function openDraft(page: Page, withActiveVersion = false) {
  await page.goto("/login");
  await page.getByLabel("Рабочий email").fill(email!);
  await page.getByLabel("Пароль").fill(password!);
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page).toHaveURL(/\/overview$/);
  const me = await (await page.request.get("/api/v1/auth/me")).json();
  const headers = { "X-CSRF-Token": me.csrf_token };
  const created = await page.request.post("/api/v1/topics", {
    headers, data: { title: "FE-001 " + crypto.randomUUID() },
  });
  expect(created.ok()).toBeTruthy();
  const topic = await created.json();
  const path = "/context/topics/" + topic.id;
  const versions = "/api/v1/topics/" + topic.id + "/versions";
  let versionId: string = topic.draft_version.id;
  const original = "Исходный текст досье";
  const write = async (summary: string) => {
    const url = versions + "/" + versionId;
    const version = await (await page.request.get(url)).json();
    const saved = await page.request.put(url, {
      headers,
      data: { expected_revision: version.revision, dossier: { ...version.dossier, summary } },
    });
    expect(saved.ok()).toBeTruthy();
  };
  await write(original);
  if (withActiveVersion) {
    const activated = await page.request.post("/api/v1/topics/" + topic.id + "/activate", {
      headers, data: { version_id: versionId },
    });
    expect(activated.ok()).toBeTruthy();
    const draft = await page.request.post(versions, { headers });
    expect(draft.ok()).toBeTruthy();
    versionId = (await draft.json()).id;
  }
  const input = page.locator("textarea").first();
  const dialog = page.getByRole("dialog", { name: "Несохранённые правки" });
  const allTopics = page.getByRole("link", { name: "Все темы" });
  await page.goto(path);
  await expect(input).toHaveValue(original);
  return { path, write, original, input, dialog, allTopics };
}

test("уход к списку: остаться, отбросить и уйти без предупреждения", async ({ page }) => {
  const { path, original, input, dialog, allTopics } = await openDraft(page);
  await input.fill("Несохранённый текст");
  await allTopics.click();
  await expect(dialog).toBeVisible();
  await dialog.getByRole("button", { name: "Остаться" }).click();
  await expect(page).toHaveURL(new RegExp(path + "$"));
  await expect(input).toHaveValue("Несохранённый текст");

  await allTopics.click();
  await dialog.getByRole("button", { name: "Уйти без сохранения" }).click();
  await expect(page).toHaveURL(/\/context\/topics$/);
  await page.goto(path);
  await expect(input).toHaveValue(original);
  await input.fill("Временная правка");
  await input.fill(original);
  await allTopics.click();
  await expect(page).toHaveURL(/\/context\/topics$/);
  await expect(dialog).toHaveCount(0);
});

test("переход в другой раздел после сохранения", async ({ page }) => {
  const { path, input, dialog, allTopics } = await openDraft(page);
  await input.fill("Сохранено перед переходом");
  await page.getByRole("navigation", { name: "Основная навигация" }).getByRole("link", { name: "Личности" }).click();
  await dialog.getByRole("button", { name: "Сохранить и продолжить" }).click();
  await expect(page).toHaveURL(/\/personas$/);
  await page.goto(path);
  await expect(input).toHaveValue("Сохранено перед переходом");
  await allTopics.click();
  await expect(page).toHaveURL(/\/context\/topics$/);
});

test("конфликт ревизий оставляет текст и останавливает переход", async ({ page }) => {
  const { path, input, dialog, allTopics, write } = await openDraft(page);
  await input.fill("Мои правки");
  await write("Правки другого редактора");
  await allTopics.click();
  await dialog.getByRole("button", { name: "Сохранить и продолжить" }).click();
  await expect(dialog.getByRole("alert")).toBeVisible();
  await expect(page).toHaveURL(new RegExp(path + "$"));
  await dialog.getByRole("button", { name: "Остаться" }).click();
  await expect(input).toHaveValue("Мои правки");
});

test("смена версии: отмена и сохранение черновика перед переключением", async ({ page }) => {
  const { original, input, dialog } = await openDraft(page, true);
  const active = page.getByRole("button", { name: /^v1\.0/ });
  const draft = page.getByRole("button", { name: /^v1\.1/ });
  await input.fill("Правки версии 1.1");
  await active.click();
  await dialog.getByRole("button", { name: "Остаться" }).click();
  await expect(draft).toHaveAttribute("aria-pressed", "true");
  await expect(input).toHaveValue("Правки версии 1.1");

  await active.click();
  await dialog.getByRole("button", { name: "Сохранить и продолжить" }).click();
  await expect(active).toHaveAttribute("aria-pressed", "true");
  await expect(input).toHaveValue(original);
  await draft.click();
  await expect(input).toHaveValue("Правки версии 1.1");
  await expect(dialog).toHaveCount(0);
});

test("перезагрузка и закрытие запрашивают подтверждение браузера", async ({ page }) => {
  const { input } = await openDraft(page);
  await input.click();
  await input.fill("Правки перед перезагрузкой");
  const warning = page.waitForEvent("dialog");
  await page.evaluate(() => { window.setTimeout(() => window.location.reload(), 0); });
  const prompt = await warning;
  const type = prompt.type();
  await prompt.dismiss();
  expect(type).toBe("beforeunload");
  await expect(input).toHaveValue("Правки перед перезагрузкой");

  const closingWarning = page.waitForEvent("dialog");
  const close = page.close({ runBeforeUnload: true });
  const closePrompt = await closingWarning;
  expect(closePrompt.type()).toBe("beforeunload");
  await closePrompt.dismiss();
  await close;
  await expect(input).toHaveValue("Правки перед перезагрузкой");
});
