import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";

const fixture = JSON.parse(readFileSync(new URL("../../api/tests/fixtures/r65_profile_v2.json", import.meta.url), "utf8")) as { legend: string };

test.skip(process.env.R65_SYNTHETIC_E2E !== "1", "Требуется изолированный стенд R6.5");

test("студия сохраняет ручной текст, происхождение и историю при пересборке", async ({ page, baseURL }) => {
  test.setTimeout(60_000);
  expect(new URL(baseURL!).hostname).toMatch(/^(localhost|127\.0\.0\.1)$/);
  await page.goto("/login");
  await page.getByLabel("Рабочий email").fill("editor@example.org");
  await page.getByLabel("Пароль").fill("r5-synthetic-password");
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page).toHaveURL(/\/overview/);
  await page.goto("/personas");
  await page.getByRole("button", { name: "Создать личность" }).click();
  await page.getByLabel("Имя вымышленной персоны").fill("Марта");
  await page.getByLabel("Свободное описание").fill(fixture.legend);
  await page.getByRole("button", { name: "Создать и сформировать профиль" }).click();
  await expect(page).toHaveURL(/\/personas\/[\da-f-]+\?profileRun=/);

  const root = "/api/v1" + new URL(page.url()).pathname;
  const read = async (path: string) => {
    const response = await page.request.get(root + path);
    expect(response.ok(), await response.text()).toBe(true);
    return response.json();
  };
  const draft = (await read("")).draft_version.id as string;
  const version = (id: string) => read("/versions/" + id);
  const review = page.getByRole("button", { name: "Формирование ИИ" });
  const studio = page.getByRole("tab", { name: "Цельный профиль", exact: true });
  const apply = page.getByRole("button", { name: "Применить выбранное", exact: true });

  await expect(apply).toBeEnabled({ timeout: 20_000 });
  await page.getByText(/^Поля девяти разделов/).click();
  await page.getByRole("checkbox", { name: "Легенда и биография · Род занятий", exact: true }).uncheck();
  await apply.click();
  await expect.poll(async () => (await version(draft)).passport.schema_version).toBe(2);

  const { passport } = await version(draft);
  expect(passport.sections.legend.fields.occupation.value).toBeNull();
  const fragments = passport.portrait.blocks.map(
    ({ start, end, kind }: { start: number; end: number; kind: string }) =>
      ({ text: passport.portrait.text.slice(start, end), kind }),
  );
  expect(fragments).toContainEqual({ text: "Марта ведёт складской учёт в учебной мастерской.", kind: "hypothesis" });
  expect(fragments.some(({ text }: { text: string }) => text.includes("📚"))).toBe(true);

  await studio.click();
  const manual = "Сотрудник сохранил собственное описание.";
  await page.getByRole("button", { name: "Изменить", exact: true }).click();
  await page.getByLabel("Текст профиля").fill(manual);
  await page.getByRole("button", { name: "Сохранить", exact: true }).click();
  await expect.poll(async () => (await version(draft)).passport.portrait.text).toBe(manual);
  await page.reload();
  await studio.click();
  await expect(page.getByText(manual, { exact: true }).first()).toBeVisible();

  await review.click();
  await page.getByRole("button", { name: "Подготовить пересборку" }).click();
  const rebuild = page.getByRole("button", { name: "Применить как новый черновик" });
  await expect(rebuild).toBeEnabled({ timeout: 20_000 });
  await rebuild.click();
  await page.getByRole("dialog").getByRole("button", { name: "Заменить черновик" }).click();
  await expect.poll(async () => (await read("")).draft_version?.id).not.toBe(draft);

  const persona = await read("");
  expect(persona.active_version).toBeNull();
  expect(persona.source_materials.find(({ kind }: { kind: string }) => kind === "original_legend").content).toBe(fixture.legend);
  expect((await version(draft)).state).toBe("superseded");
  expect((await version(draft)).passport.portrait.text).toBe(manual);
  const current = await version(persona.draft_version.id);
  expect(current.passport.portrait.blocks[0].kind).toBe("source");
});
