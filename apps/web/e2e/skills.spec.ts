import { expect, test } from "@playwright/test";

const password = process.env.R3_SYNTHETIC_PASSWORD;
test.skip(process.env.R3_SYNTHETIC_E2E !== "1" || !password, "Требуется отдельный стенд Р3 с синтетическим ИИ");

test("навык: инструкция, проба, источники, публикация, запуск, расходы и возврат", async ({ page, browser, baseURL }) => {
  expect(["127.0.0.1", "localhost"]).toContain(new URL(baseURL!).hostname);
  const skill = "/lab/skills/topic-researcher";
  const login = async (target: typeof page, role: string) => {
    await target.goto("/login");
    await target.getByLabel("Рабочий email").fill(role + "@r3.example.invalid");
    await target.getByLabel("Пароль").fill(password!);
    await target.getByRole("button", { name: "Войти", exact: true }).click();
    await expect(target).toHaveURL(/\/overview/);
  };
  await login(page, "editor");
  const session = await page.request.get("/api/v1/auth/me");
  expect(session.ok()).toBe(true);
  const { csrf_token } = await session.json();
  const material = await page.request.post("/api/v1/knowledge/texts", {
    headers: { "X-CSRF-Token": csrf_token },
    data: { title: "Синтетический материал о мосте", text: "Подрядчик сообщил: работы на мосту по Лесной улице завершатся 25 ноября. Объезд по Садовой." },
  });
  expect(material.status()).toBe(201);
  await page.goto("/lab/skills");
  await page.getByRole("link", { name: /Карточка понимания материала/ }).click();
  await expect(page).toHaveURL(new RegExp(skill + "$"));
  const instruction = page.getByLabel("Инструкция для навыка");
  await instruction.fill("Р3: выдели только сведения о мосте с цитатами.");
  await page.getByRole("button", { name: "Сохранить черновик" }).click();
  await expect(page.getByText("Черновик сохранён.")).toBeVisible();
  await page.reload();
  await expect(instruction).toHaveValue("Р3: выдели только сведения о мосте с цитатами.");

  await page.getByLabel("Название проверки").fill("Проба черновика");
  await page.getByRole("checkbox", { name: "Синтетический материал о мосте" }).check();
  await page.getByRole("button", { name: "Запустить", exact: true }).click();
  const result = page.locator("section").filter({ has: page.getByRole("heading", { name: "Проба черновика" }) });
  await expect(result.getByText("Ремонт моста на Лесной, объезд по Садовой.")).toBeVisible();
  await expect(result.getByRole("link", { name: "Синтетический материал о мосте" })).toHaveAttribute("href", /\/context\/knowledge\?material=/);
  await expect(result.getByText("Подтверждено 0,25 ₽")).toBeVisible();

  await page.getByRole("button", { name: "Опубликовать черновик" }).click();
  const version = page.getByLabel("Версия для просмотра");
  const published = version.getByRole("option", { name: /^Версия (?!1\.0)/ });
  await expect(published).toHaveCount(1);
  const label = await published.getAttribute("value");
  await version.selectOption(label!);
  await page.getByRole("button", { name: "Сделать рабочей" }).click();
  await expect(page.getByText("Рабочая версия:", { exact: false }).getByText(label!, { exact: true })).toBeVisible();
  await page.getByLabel("Что запустить").selectOption("active");
  await page.getByLabel("Название проверки").fill("Прогон рабочей версии");
  await page.getByRole("button", { name: "Запустить", exact: true }).click();
  const active = page.locator("section").filter({ has: page.getByRole("heading", { name: "Прогон рабочей версии" }) });
  await expect(active.getByText("Ремонт моста на Лесной, объезд по Садовой.")).toBeVisible();
  await expect(active.getByText("Версия: " + label, { exact: false })).toBeVisible();
  await expect(active.getByText(/Есть расходы с неизвестной стоимостью/)).toBeVisible();

  await page.getByRole("button", { name: "Вернуть 1.0" }).click();
  await expect(page.getByText("Рабочая версия:", { exact: false }).getByText("1.0", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Обновить историю" }).click();
  await expect(page.getByRole("button", { name: /Проба черновика.*Подтверждено 0,25 ₽/ })).toBeVisible();
  await expect(page.getByRole("button", { name: /Прогон рабочей версии.*Есть расходы с неизвестной стоимостью/ })).toBeVisible();

  const context = await browser.newContext();
  try {
    const operator = await context.newPage();
    await login(operator, "operator");
    await operator.goto(skill);
    await expect(operator.getByText("Нет доступа")).toBeVisible();
  } finally {
    await context.close();
  }
});
