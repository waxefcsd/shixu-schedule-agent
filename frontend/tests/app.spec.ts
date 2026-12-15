import { test, expect } from "@playwright/test";

test("response checkpoint restores the conversation without replaying a write", async ({
  page,
}) => {
  let complete = false;
  await page.addInitScript(() =>
    localStorage.setItem("shixu-conversation", "saved"),
  );
  await page.route("**/api/conversations/saved", (route) =>
    route.fulfill({
      json: {
        running: complete ? null : "original",
        messages: complete
          ? [{ role: "assistant", content: "原请求已完成" }]
          : [],
        pending_operation: null,
        undoable: null,
      },
    }),
  );
  await page.route("**/api/requests/original", (route) => {
    complete = true;
    return route.fulfill({ json: { status: "done", response: null } });
  });
  let writes = 0;
  await page.route("**/messages", (route) => {
    writes++;
    return route.abort();
  });
  await page.goto("/");
  await expect(page.getByText("原请求已完成")).toBeVisible();
  expect(writes).toBe(0);
  await page.getByLabel("操作权限").selectOption("confirm");
  await page.getByLabel("推荐时段偏好").selectOption("morning");
  await page.reload();
  await expect(page.getByLabel("操作权限")).toHaveValue("confirm");
  await expect(page.getByLabel("推荐时段偏好")).toHaveValue("morning");
});

test("desktop: onboarding, suggestions, date navigation and configuration error", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "让安排，自然发生。" }),
  ).toBeVisible();
  await page.getByRole("button", { name: /安排一件事 明天下午3点/ }).click();
  await expect(page.getByRole("textbox", { name: "输入日程需求" })).toHaveValue(
    "明天下午3点和老王在会议室A开会",
  );
  await page.getByRole("button", { name: "发送消息" }).click();
  await expect(page.getByRole("alert")).toContainText("尚未配置 LLM");
  await expect(page.getByRole("button", { name: "重试此请求" })).toBeVisible();
  await page.getByRole("button", { name: "新建对话" }).click();
  await expect(
    page.getByRole("heading", { name: "让安排，自然发生。" }),
  ).toBeVisible();
  const input = page.getByLabel("选择日期");
  await input.fill("2027-01-01");
  await page.getByRole("button", { name: "后一天" }).click();
  await expect(input).toHaveValue("2027-01-02");
  await page.screenshot({ path: "test-results/desktop.png", fullPage: true });
});

test("mobile: agenda switch, no horizontal overflow, persistent conversation", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  await page.getByRole("button", { name: "日程", exact: true }).click();
  await expect(page.getByRole("heading", { name: "我的日程" })).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "留白，也是好安排" }),
  ).toBeVisible();
  await expect
    .poll(() =>
      page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth,
      ),
    )
    .toBe(true);
  await page.screenshot({ path: "test-results/mobile.png", fullPage: true });
  await page.getByRole("button", { name: "对话", exact: true }).click();
  const cid = await page.evaluate(() =>
    localStorage.getItem("shixu-conversation"),
  );
  await page.reload();
  await expect
    .poll(() => page.evaluate(() => localStorage.getItem("shixu-conversation")))
    .toBe(cid);
});

test("network response loss recovers original result without sending another write", async ({
  page,
}) => {
  let writes = 0;
  await page.route("**/api/conversations/*/messages", async (route) => {
    writes++;
    await route.abort("failed");
  });
  await page.route("**/api/requests/*", async (route) =>
    route.fulfill({
      json: {
        status: "done",
        response: {
          reply: "原请求已恢复，请核对日程。",
          event_cards: [],
          pending_operation: null,
        },
      },
    }),
  );
  await page.goto("/");
  await page
    .getByRole("textbox", { name: "输入日程需求" })
    .fill("测试断线恢复");
  await page.getByRole("button", { name: "发送消息" }).click();
  await expect(
    page.getByText("原请求已恢复，请核对日程。", { exact: true }),
  ).toBeVisible();
  expect(writes).toBe(1);
  await expect(page.getByRole("alert")).toHaveCount(0);
});

test("slow old date response cannot overwrite newly selected agenda", async ({
  page,
}) => {
  await page.route("**/api/events?*", async (route) => {
    const day = new URL(route.request().url()).searchParams.get("day");
    if (day === "2027-01-01")
      await new Promise((resolve) => setTimeout(resolve, 700));
    const events = day?.startsWith("2027-01")
      ? [
          {
            id: day,
            title: day === "2027-01-01" ? "旧日程" : "新日程",
            version: 1,
            start_at: day + "T15:00:00+08:00",
            end_at: day + "T16:00:00+08:00",
            location: "",
            participants: [],
            notes: "",
          },
        ]
      : [];
    await route.fulfill({
      json: { events, total: events.length, has_more: false },
    });
  });
  await page.goto("/");
  const input = page.getByLabel("选择日期");
  await input.fill("2027-01-01");
  await input.fill("2027-01-02");
  await expect(
    page.getByRole("heading", { name: "新日程", exact: true }),
  ).toBeVisible();
  await page.waitForTimeout(900);
  await expect(
    page.getByRole("heading", { name: "旧日程", exact: true }),
  ).toHaveCount(0);
});
