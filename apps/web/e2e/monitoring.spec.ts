import { expect, test } from "@playwright/test";

const email = process.env.E2E_EMAIL;
const password = process.env.E2E_PASSWORD;
test.skip(!email || !password, "Задайте E2E_EMAIL и E2E_PASSWORD (учётка с ролью editor)");

test("мониторинг: настроить тему → сохранить → перезагрузить → увидеть в обзоре", async ({ page }) => {
  await page.goto("/login");
  await page.getByLabel("Рабочий email").fill(email!);
  await page.getByLabel("Пароль").fill(password!);
  await page.getByRole("button", { name: "Войти" }).click();
  await expect(page).toHaveURL(/\/overview/);
  const me = await (await page.request.get("/api/v1/auth/me")).json();
  const headers = { "X-CSRF-Token": me.csrf_token };
  const title = `E2E Мониторинг ${Date.now()}`;
  const created = await page.request.post("/api/v1/topics", { headers, data: { title } });
  expect(created.ok()).toBeTruthy();
  const topic = await created.json();
  const versionUrl = `/api/v1/topics/${topic.id}/versions/${topic.draft_version.id}`;
  const version = await (await page.request.get(versionUrl)).json();
  const saved = await page.request.put(versionUrl, {
    headers, data: { expected_revision: version.revision, dossier: { ...version.dossier, summary: "Тестовое досье для проверки настроек мониторинга" } },
  });
  expect(saved.ok()).toBeTruthy();
  const activated = await page.request.post(`/api/v1/topics/${topic.id}/activate`, { headers, data: { version_id: version.id } });
  expect(activated.ok()).toBeTruthy();
  const sourceName = `E2E Источник ${Date.now()}`;
  const source = await page.request.post("/api/v1/sources", {
    headers, data: { name: sourceName, url: "https://example.org/feed", access_method: "rss" },
  });
  expect(source.ok()).toBeTruthy();

  await page.goto(`/context/topics/${topic.id}?tab=monitoring`);
  await expect(page.getByRole("heading", { name: "Мониторинг темы", exact: true })).toBeVisible();
  await page.getByRole("checkbox", { name: sourceName }).check();
  await page.getByLabel("Частота", { exact: true }).selectOption("weekly");
  await page.getByLabel("На что обратить внимание").fill("Сроки ремонта и вопросы о транспорте");
  await page.getByRole("checkbox", { name: "выключен", exact: true }).check();
  await expect(page.getByRole("button", { name: "Запустить сейчас" })).toBeDisabled();
  await page.getByRole("button", { name: "Сохранить", exact: true }).click();
  await expect(page.getByRole("button", { name: "Сохранить", exact: true })).toBeDisabled();
  await page.reload();
  await expect(page.getByRole("checkbox", { name: "включён", exact: true })).toBeChecked();
  await expect(page.getByRole("checkbox", { name: sourceName })).toBeChecked();
  await expect(page.getByLabel("Частота", { exact: true })).toHaveValue("weekly");
  await expect(page.getByLabel("На что обратить внимание")).toHaveValue("Сроки ремонта и вопросы о транспорте");
  const tabs = page.getByRole("navigation", { name: "Разделы темы" });
  await tabs.getByRole("button", { name: "Досье", exact: true }).click();
  await expect(page).toHaveURL(/tab=dossier/);
  await page.reload();
  await tabs.getByRole("button", { name: "Мониторинг", exact: true }).click();
  await expect(page).toHaveURL(/tab=monitoring/);
  await expect(page.getByLabel("На что обратить внимание")).toHaveValue("Сроки ремонта и вопросы о транспорте");
  await page.screenshot({ path: "test-results/monitoring-desktop.png", fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: "test-results/monitoring-mobile.png", fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBeTruthy();
  await page.goto("/context/monitoring");
  await expect(page.getByRole("link", { name: title, exact: true })).toBeVisible();
});
