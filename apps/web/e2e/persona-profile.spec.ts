import { expect, test } from "@playwright/test";

const password = process.env.R4_SYNTHETIC_PASSWORD;
test.skip(process.env.R4_SYNTHETIC_E2E !== "1" || !password, "Требуется локальный стенд с имитатором Р4");

test("профиль из легенды сохраняет правки и допускает выборочное повторное заполнение", async ({ page, baseURL }) => {
  expect(["127.0.0.1", "localhost"]).toContain(new URL(baseURL!).hostname);
  await page.goto("/login");
  await page.getByLabel("Рабочий email").fill("editor@r4.example.invalid");
  await page.getByLabel("Пароль").fill(password!);
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page).toHaveURL(/\/overview/);
  await page.goto("/personas");
  await page.getByRole("button", { name: "Создать личность" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("radio", { name: /ИИ-черновик/ }).click();
  await dialog.getByLabel("Имя вымышленной персоны").fill("Вымышленная Лина");
  await dialog.getByLabel("Исходная легенда").fill("Вымышленная персона. Работала библиотекарем. Дата переезда неизвестна.");
  await dialog.getByRole("button", { name: "Создать черновик" }).click();
  await expect(page).toHaveURL(/\/personas\/[0-9a-f-]+$/);

  const personaPath = "/api/v1" + new URL(page.url()).pathname;
  const persona = await (await page.request.get(personaPath)).json();
  const versionPath = personaPath + "/versions/" + persona.draft_version.id;
  const readPassport = async () => (await (await page.request.get(versionPath)).json()).passport;
  const profileTab = page.getByRole("tab", { name: "Черновик ИИ" });
  const passportTab = page.getByRole("tab", { name: "Паспорт", exact: true });
  const familySection = page.getByRole("navigation", { name: "Разделы паспорта" }).getByRole("button", { name: /Семья и окружение/ });
  await profileTab.click();
  await expect(page.getByRole("heading", { name: "Подготовка ещё не запускалась" })).toBeVisible();
  const refreshed = page.waitForResponse((response) => new URL(response.url()).pathname === personaPath + "/profile-runs");
  await page.getByRole("button", { name: "Обновить данные" }).click();
  expect((await refreshed).ok()).toBe(true);
  await expect(page.getByText("Не удалось обновить данные. Попробуйте ещё раз.")).toHaveCount(0);

  await page.getByRole("button", { name: "Подготовить все разделы" }).click();
  await expect(page.getByText("Из описания: библиотекарем")).toBeVisible();
  await expect(page.getByText("Гипотеза ИИ: Предположительно много читает")).toBeVisible();
  await expect(page.getByText("Пробелы", { exact: true })).toBeVisible();
  await expect(page.getByText("Противоречия", { exact: true })).toBeVisible();

  await passportTab.click();
  await familySection.click();
  await page.getByLabel("Развёрнутое описание раздела").fill("Ручное описание, введённое после запуска.");
  await profileTab.click();
  await expect(page.getByText("Сначала сохраните ручные изменения паспорта.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Подготовить все разделы" })).toBeDisabled();
  await page.getByRole("checkbox", { name: "Принять раздел Семья и окружение" }).check();
  await expect(page.getByRole("button", { name: "Принять выбранные разделы" })).toBeDisabled();
  await page.getByRole("button", { name: "Сохранить", exact: true }).click();
  await expect(page.getByText(/^Сохранено/).first()).toBeVisible();
  const before = await readPassport();
  await page.getByRole("checkbox", { name: "Принять раздел Легенда и биография" }).check();
  await page.getByRole("button", { name: "Принять выбранные разделы" }).click();
  await expect(page.getByText("Решение сохранено", { exact: true })).toBeVisible();
  const first = await readPassport();
  expect(first.sections.legend.fields.occupation).toMatchObject({ value: "библиотекарем", source_kind: "original_legend" });
  expect(first.sections.legend.fields.geography).toEqual(before.sections.legend.fields.geography);
  expect(first.sections.family.narrative).toBe("Ручное описание, введённое после запуска.");
  expect(first.sections.family.fields.household).toMatchObject({ value: "Предположительно много читает", certainty: "hypothesis" });
  expect(first.sections.speech).toEqual(before.sections.speech);

  const verified = await (await page.request.get(versionPath)).json();
  expect(verified.profile_provenance["legend.occupation"]?.quote).toBe("Работала библиотекарем");
  await passportTab.click();
  await page.getByRole("navigation", { name: "Разделы паспорта" })
    .getByRole("button", { name: /Легенда и биография/ }).click();
  await page.locator('[id="passport-field-legend.occupation"] summary').filter({ hasText: "Сведения о поле" }).click();
  await expect(page.getByText("Цитата из исходного описания: «Работала библиотекарем»")).toBeVisible();
  await profileTab.click();

  await page.getByLabel("Повторить отдельный раздел").selectOption("family");
  await page.getByRole("button", { name: "Подготовить раздел", exact: true }).click();
  await expect(page.getByText("Гипотеза ИИ: Новое предположение")).toBeVisible();
  await page.getByRole("checkbox", { name: "Принять раздел Семья и окружение" }).check();
  await page.getByRole("button", { name: "Принять выбранные разделы" }).click();
  await expect(page.getByText("Решение сохранено", { exact: true })).toBeVisible();
  await page.reload();
  await familySection.click();
  await expect(page.getByLabel("Развёрнутое описание раздела")).toHaveValue("Ручное описание, введённое после запуска.");
  const final = await readPassport();
  expect(final.sections.family.fields.household).toMatchObject({ value: "Новое предположение", certainty: "hypothesis" });
  expect(final.sections.legend).toEqual(first.sections.legend);
  expect(final.sections.speech).toEqual(first.sections.speech);

  await page.getByRole("navigation", { name: "Разделы паспорта" }).getByRole("button", { name: /Легенда и биография/ }).click();
  await page.locator('[id="passport-field-legend.occupation"] summary').filter({ hasText: "Сведения о поле" }).click();
  await expect(page.getByText(/Цитата из исходного описания:.*библиотекарем/)).toBeVisible();
  await page.getByLabel("Род занятий", { exact: true }).fill("Ручная правка профессии");
  await page.getByRole("button", { name: "Сохранить", exact: true }).click();
  await expect(page.getByText(/^Сохранено/).first()).toBeVisible();
  const updated = await (await page.request.get(versionPath)).json();
  expect(updated.passport.sections.legend.fields.occupation.value).toBe("Ручная правка профессии");
  expect(updated.profile_provenance?.["legend.occupation"]).toBeUndefined();
  await expect(page.getByText(/Цитата из исходного описания:.*библиотекарем/)).toHaveCount(0);
  expect((await (await page.request.get(personaPath)).json()).active_version).toBeNull();
});
