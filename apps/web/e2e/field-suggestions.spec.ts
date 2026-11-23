import { expect, test } from "@playwright/test";

const email = process.env.E2E_EMAIL;
const password = process.env.E2E_PASSWORD;
test.skip(!email || !password, "Задайте E2E_EMAIL и E2E_PASSWORD (редактор, подключён ИИ)");

test("пустое поле: контекст несохранённых правок → варианты → выбор → сохранённый паспорт", async ({ page }) => {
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
  await page.getByLabel("Род занятий", { exact: true }).fill("Библиотекарь");
  const previewResponse = page.waitForResponse((r) => r.url().endsWith("/field-suggestions") && r.request().method() === "POST");
  const target = page.getByLabel("Жизненная ситуация", { exact: true });
  await target.click();
  const response = await previewResponse;
  expect(response.ok()).toBeTruthy();
  const preview = await response.json();
  expect(preview.proposals.length).toBeGreaterThan(0);
  const request = response.request().postDataJSON();
  expect(request.passport.sections.legend.fields.occupation.value).toBe("Библиотекарь");
  await expect(target).toHaveValue("");
  const panel = page.getByRole("region", { name: "Варианты ИИ: Жизненная ситуация" });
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
