import { expect, test, type Page } from "@playwright/test";

const fact = "График ремонта моста опубликован";
const publication = fact + ". Когда откроют проезд?";
const source = "https://synthetic.invalid/bridge";
const password = "r5-synthetic-password";

test.skip(process.env.R6_SYNTHETIC_E2E !== "1", "Изолированный Linux R6");
test.setTimeout(150_000);

async function login(page: Page, role: string) {
  await page.goto("/login");
  await page.getByLabel("Рабочий email").fill(role + "@example.org");
  await page.getByLabel("Пароль").fill(password);
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page).not.toHaveURL(/\/login/);
}

test("песочница сохраняет проверенный результат и читает его без повторной отправки", async ({ page, browser, baseURL }) => {
  expect(new URL(baseURL!).hostname).toBe("localhost");
  await login(page, "editor");
  await page.goto("/lab/sandbox");
  await expect(page.getByRole("heading", { name: "Песочница" })).toBeVisible();

  let posts = 0;
  page.on("request", (req) => {
    if (req.method() === "POST" && new URL(req.url()).pathname === "/api/v1/tasks") posts++;
  });
  const start = page.getByRole("button", { name: "Запустить испытание" });
  await expect(start).toBeDisabled();
  await page.getByLabel("Текст публикации").fill(publication);
  await page.getByLabel("Дополнительные материалы").setInputFiles({
    name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("bridge fixture"),
  });
  await page.getByText(/^Аналитические персоны/).click();
  await page.getByRole("checkbox", { name: /Синтетическая карточка/ }).check();
  expect(posts).toBe(0);
  const queued = page.waitForResponse((response) =>
    new URL(response.url()).pathname === "/api/v1/tasks" && response.request().method() === "POST",
  );
  await start.click();
  const accepted = await queued;
  expect(accepted.status()).toBe(202);
  const { id } = await accepted.json();
  await expect(page).toHaveURL(new RegExp("trial=" + id));
  const result = () => expect(page.getByRole("heading", { name: "Краткое разъяснение" })).toBeVisible({ timeout: 100_000 });
  await result();
  await expect(page.getByText(/Публичный автор: не назначен/)).toBeVisible();
  await expect(page.getByText(/Подтверждённые расходы:/)).toContainText(/2(?:,0+)? ₽/);
  const status = await page.request.get("/api/v1/tasks/" + id);
  expect(status.status()).toBe(200);
  const task = await status.json();
  expect(task).toMatchObject({
    analysis_status: "done", perspective_status: "done", output_status: "done",
    context_freshness: "current", cost_uncertain: false,
  });
  expect(task.context.topic.title).toBe("Ремонт моста");
  expect(task.passports).toHaveLength(1);
  expect(task.output.confirmed[0].evidence.sources[0].url).toBe(source);
  expect(task.materials).toEqual(expect.arrayContaining([expect.objectContaining({ title: "notes.txt", has_file: true })]));
  await page.reload();
  await result();
  expect(posts).toBe(1);

  const other = await browser.newContext({ baseURL });
  try {
    const operator = await other.newPage();
    await login(operator, "operator");
    expect((await operator.request.get("/api/v1/tasks/" + id)).status()).toBe(404);
  } finally {
    await other.close();
  }
});
