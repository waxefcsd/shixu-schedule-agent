import { test, expect } from "@playwright/test";

test("real model: React chat → tools → SQLite → agenda, confirmation and reload", async ({
  page,
  request,
}) => {
  test.setTimeout(360_000);
  expect((await request.post("/__test/reset")).ok()).toBe(true);
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto("/?debug=1");
  await page.getByLabel("选择日期").fill("2026-09-05");
  const input = page.getByRole("textbox", { name: "输入日程需求" });
  async function send(text: string) {
    await input.fill(text);
    const response = page.waitForResponse(
      (r) => r.url().endsWith("/messages") && r.request().method() === "POST",
      { timeout: 100_000 },
    );
    await page.getByRole("button", { name: "发送消息" }).click();
    const r = await response;
    expect(r.ok()).toBe(true);
    const result = await r.json();
    await expect(page.locator(".thinking")).toHaveCount(0);
    return result;
  }
  const agenda = page.getByRole("complementary", { name: "我的日程" });
  let result = await send("明天下午3点和老王在会议室A开项目会");
  expect(result.mutations[0].action).toBe("create");
  await expect(page.getByText("执行证据", { exact: true })).toBeVisible();
  await page.getByText("执行证据", { exact: true }).click();
  await expect(
    page.getByText("committed / model_response", { exact: true }),
  ).toBeVisible();
  await expect(
    agenda.getByRole("heading", { name: "项目会", exact: true }),
  ).toBeVisible();
  result = await send("明天有什么安排");
  expect(
    result.trace.some((t: { tool: string }) => t.tool === "search_events"),
  ).toBe(true);
  await expect(page.locator(".result-cards")).toBeVisible();
  await page.reload();
  await expect(page.locator(".result-cards")).toBeVisible();
  await page.getByLabel("选择日期").fill("2026-09-05");
  result = await send("把明天和老王的项目会改到后天上午10点，地点保持不变");
  expect(result.mutations[0].action).toBe("update");
  expect(result.mutations[0].events[0].start_at).toBe(
    "2026-09-06T02:00:00+00:00",
  );
  expect(result.mutations[0].events[0].location).toBe("会议室A");
  await page.getByLabel("选择日期").fill("2026-09-06");
  await expect(
    agenda.getByRole("heading", { name: "项目会", exact: true }),
  ).toBeVisible();
  result = await send("后天上午10点写周报");
  expect(result.mutations).toHaveLength(0);
  await expect(page.getByText("发现时间冲突", { exact: true })).toBeVisible();
  expect((await request.get("/api/events")).ok()).toBe(true);
  await expect(agenda.locator(".event-card")).toHaveCount(1);
  await page.getByRole("button", { name: "确认执行", exact: true }).click();
  await expect(agenda.locator(".event-card")).toHaveCount(2);
  await page.screenshot({
    path: "test-results/live-conflict-confirmed.png",
    fullPage: true,
  });
  result = await send("删掉后天上午10点的周报，保留项目会");
  expect(result.mutations[0].action).toBe("delete");
  await expect(agenda.locator(".event-card")).toHaveCount(1);
  await page.reload();
  await page.getByLabel("选择日期").fill("2026-09-06");
  await expect(agenda.locator(".event-card")).toHaveCount(1);
  const events = await (await request.get("/api/events")).json();
  expect(events.total).toBe(1);
  expect(events.events[0].title).toBe("项目会");
  await send(
    "把后天和老王的项目会挪到下周上午，给三个空闲时段，等我确认后再改",
  );
  await expect(page.locator(".slot-choice")).toHaveCount(3);
  await page.reload();
  await expect(page.locator(".slot-choice")).toHaveCount(3);
  await page.locator(".slot-choice").nth(1).click();
  await expect(page.getByText("确认改期", { exact: true })).toBeVisible();
  expect(
    (await (await request.get("/api/events")).json()).events[0].start_at,
  ).toBe("2026-09-06T02:00:00+00:00");
  await page.getByRole("button", { name: "确认执行" }).click();
  await expect(page.locator(".confirmation")).toHaveCount(0);
  await page.locator(".restore summary").click();
  await page.getByRole("button", { name: "恢复以上日程" }).click();
  await expect(page.getByText(/已恢复原日程/)).toBeVisible();
  expect(
    (await (await request.get("/api/events")).json()).events[0].start_at,
  ).toBe("2026-09-06T02:00:00+00:00");
});
