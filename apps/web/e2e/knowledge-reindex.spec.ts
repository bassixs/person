import { expect, test } from "@playwright/test";

const email = process.env.E2E_EMAIL;
const password = process.env.E2E_PASSWORD;
test.skip(!email || !password, "Нужен синтетический редактор");

test("переиндексация требует явного продолжения даже при нулевой первой пачке", async ({ page }) => {
  const cursor = "00000000-0000-4000-8000-000000000101";
  const requests: { after: string | null; key: string | undefined }[] = [];
  await page.route("**/api/v1/knowledge/index-status", (route) =>
    route.fulfill({ json: { configured: true, model: "synthetic", counts: { none: 101, failed: 0 } } }),
  );
  await page.route(/\/api\/v1\/knowledge\/reindex(?:\?.*)?$/, async (route) => {
    const req = route.request();
    expect(req.method()).toBe("POST");
    requests.push({ after: new URL(req.url()).searchParams.get("after"), key: req.headers()["idempotency-key"] });
    await route.fulfill({ json: requests.length === 1 ? { queued: 0, next_after: cursor } : { queued: 1 } });
  });
  await page.goto("/login");
  await page.getByLabel("Рабочий email").fill(email!);
  await page.getByLabel("Пароль").fill(password!);
  await page.getByRole("button", { name: "Войти", exact: true }).click();
  await expect(page).toHaveURL(/\/overview/);
  await page.goto("/context/knowledge");
  await page.getByRole("button", { name: "Проиндексировать 101" }).click();
  const next = page.getByRole("button", { name: "Поставить следующий пакет" });
  await expect(next).toBeVisible();
  expect(requests).toHaveLength(1);
  expect(requests[0].after).toBeNull();
  await next.click();
  await expect(page.getByText("Поставлено в очередь: 1")).toBeVisible();
  await expect(next).toHaveCount(0);
  expect(requests).toHaveLength(2);
  expect(requests[1].after).toBe(cursor);
  expect(requests[0].key).toMatch(/^[a-f0-9-]{36}$/);
  expect(requests[1].key).toMatch(/^[a-f0-9-]{36}$/);
  expect(requests[0].key).not.toBe(requests[1].key);
});
