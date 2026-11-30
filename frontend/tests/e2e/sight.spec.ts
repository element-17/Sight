import { test, expect, type Page } from "@playwright/test";
import { ids, installMockApi, graphNode } from "./fixtures";
import type { GraphNode } from "../../src/types";
test.beforeEach(async ({ page }) => {
  await installMockApi(page);
});
test("server errors, retry and partial-module warnings stay visible", async ({
  page,
}) => {
  let fail = true;
  await page.route("**/api/weibo/all?*", (route) =>
    fail
      ? route.fulfill({ json: { code: -1, message: "[微博] Cookie 已失效" } })
      : route.fallback(),
  );
  await page.goto("/#/weibo");
  await expect(
    page.getByText("[微博] Cookie 已失效", { exact: true }),
  ).toBeVisible();
  await page.waitForLoadState("networkidle");
  fail = false;
  await page.getByRole("button", { name: "重试", exact: true }).click();
  await expect(page.getByText("测试用户-weibo", { exact: true })).toBeVisible();
  await page.route("**/api/bilibili/all?*", (route) =>
    route.fulfill({
      json: { code: 200, data: { _errors: ["[哔哩哔哩] 关注接口限流"] } },
    }),
  );
  await page.getByRole("button", { name: /^哔哩哔哩/ }).click();
  await page.getByRole("button", {name:"刷新",exact:true}).click();
  await expect(
    page.getByText("[哔哩哔哩] 关注接口限流", { exact: true }),
  ).toBeVisible();
});
for (const id of ids)
  test(`platform ${id} keeps profile and query interactions`, async ({
    page,
  }) => {
    const errors: string[] = [];
    page.on("pageerror", (e) => errors.push(e.message));
    await page.goto(`/#/${id}`);
    await expect(
      page.getByText(`测试用户-${id}`, { exact: true }),
    ).toBeVisible();
    await expect(
      page.getByText("这是用于界面回归的公开资料示例", { exact: true }),
    ).toBeVisible();
    const input = page.locator("main input").first();
    const uid =
      id === "genshin"
        ? "987654321"
        : id === "xhs"
          ? "5d8c00000000000010000456"
          : "456";
    await input.fill(uid);
    await input.press("Enter");
    await expect(
      page.locator("main").getByText(`UID ${uid}`, { exact: true }),
    ).toBeVisible();
    expect(errors).toEqual([]);
  });
test("search, content detail and platform state reset", async ({ page }) => {
  await page.goto("/");
  await expect(
    page.getByText("测试用户-netease", { exact: true }),
  ).toBeVisible();
  const input = page.locator("main input").first();
  await input.fill("昵称");
  await input.press("Enter");
  await page.getByRole("button", { name: /搜索结果甲/ }).click();
  await expect(page.getByText("UID 201", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: /测试内容/ }).click();
  await expect(page.getByRole("dialog")).toHaveText(/测试歌单详情/);
  await expect(page.getByText("详情歌曲", { exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await page.getByRole("button", { name: /^哔哩哔哩/ }).click();
  await expect(
    page.getByText("测试用户-bilibili", { exact: true }),
  ).toBeVisible();
  await expect(page.locator("main input").first()).toHaveValue("");
});
test("timeline editing and deletion preserve the REST contract", async ({
  page,
}) => {
  await page.goto("/#/timeline");
  await page.getByRole("button", { name: "历史记录", exact: true }).click();
  await page.getByRole("button", { name: "编辑", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await dialog.locator("textarea").first().fill("修正后的记录");
  await dialog.getByRole("button", { name: "保存", exact: true }).click();
  await expect(page.getByText("修正后的记录", { exact: true })).toBeVisible();
  page.once("dialog", (d) => d.accept());
  await page.getByRole("button", { name: "删除", exact: true }).click();
  await expect(page.getByText("暂无活动记录", { exact: true })).toBeVisible();
});
test("account add/test/disable/delete and QR login", async ({ page }) => {
  await page.goto("/#/qqmusic");
  await expect(
    page.getByText("测试用户-qqmusic", { exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "账号", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByPlaceholder("备注名（可选，如：小号1）").fill("测试小号");
  await dialog
    .getByPlaceholder("粘贴另一个账号的 Cookie，添加后与主账号并行查询")
    .fill("session=mock");
  await dialog.getByRole("button", { name: "添加账号", exact: true }).click();
  await expect(dialog.getByText("测试小号", { exact: true })).toBeVisible();
  await dialog.getByRole("button", { name: "测试", exact: true }).click();
  await expect(dialog.getByText(/可用（登录：测试账号）/)).toBeVisible();
  await dialog.getByRole("button", { name: "停用", exact: true }).click();
  await expect(dialog.getByText("已停用", { exact: true })).toBeVisible();
  page.once("dialog", (d) => d.accept());
  await dialog
    .locator("button")
    .filter({ has: page.locator("svg") })
    .last()
    .click();
  await expect(dialog.getByText("测试小号", { exact: true })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "扫码查关注", exact: true }).click();
  await expect(
    page.getByText("请用手机 QQ 扫一扫登录", { exact: true }),
  ).toBeVisible();
  await expect(page.getByText("扫码关注示例", { exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
});
test("one-click browser web login saves primary and extra accounts", async ({
  page,
}) => {
  await page.goto("/#/bilibili");
  await expect(
    page.getByText("测试用户-bilibili", { exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "账号", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "跳转 哔哩哔哩 登录", exact: true }).click();
  await expect(
    dialog.getByText(/等待在 Google Chrome 窗口完成登录/),
  ).toBeVisible();
  await expect(
    dialog.getByText(/主账号登录成功：网页登录用户（已同步 5 个 Cookie）/),
  ).toBeVisible();
  await dialog.getByPlaceholder("备注名（可选，如：小号1）").fill("跳转小号");
  await dialog.getByRole("button", { name: "跳转登录添加", exact: true }).click();
  await expect(
    dialog.getByText(/附加账号「跳转小号」登录成功：网页登录用户/),
  ).toBeVisible();
  await expect(dialog.getByText("跳转小号", { exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
});
test("terminal logs fall back to polling and queue tab stays usable", async ({
  page,
}) => {
  await page.goto("/");
  await page.getByRole("button", { name: "终端", exact: true }).click();
  await expect(
    page.getByText("[netease] 资料加载完成", { exact: true }),
  ).toBeVisible();
  await page.getByPlaceholder("过滤：平台 / 状态 / 关键字…").fill("missing");
  await expect(page.getByText("没有匹配的日志", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "任务队列", exact: true }).click();
  await expect(page.getByText("空闲", { exact: true })).toBeVisible();
  await page.getByTitle("收起面板").click();
});
async function clickNode(page: Page, node: GraphNode) {
  await page.evaluate((node) => {
    const chart = (
      window as unknown as {
        __vgChart: { trigger: (event: string, data: unknown) => void };
      }
    ).__vgChart;
    chart.trigger("click", { dataType: "node", data: { raw: node } });
  }, node);
}
test("graph restore, manual identity, hide/restore, layouts, expansion and export", async ({
  page,
}) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.goto("/#/graph");
  await expect(page.getByText("3", { exact: true })).toBeVisible();
  await expect(page.locator("canvas")).toBeVisible();
  await page
    .getByTitle("设置 网易云音乐 专属搜索词（该平台搜别的词）", { exact: true })
    .click();
  await expect(page.locator('input[data-pid="netease"]')).toBeFocused();
  await page.locator('input[data-pid="netease"]').fill("取消编辑");
  await page.keyboard.press("Escape");
  await expect(
    page.getByTitle("网易云音乐 专属搜索词：专属昵称", { exact: true }),
  ).toBeVisible();
  const first = graphNode("netease", "1", "示例"),
    second = graphNode("bilibili", "2", "示例");
  await clickNode(page, first);
  await expect(page.getByText("UID：1", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "标记同人", exact: true }).click();
  await clickNode(page, second);
  await expect(
    page.getByText("已手动标记同人：示例 ↔ 示例", { exact: true }),
  ).toBeVisible();
  await clickNode(page, first);
  await page.getByRole("button", { name: "不看", exact: true }).click();
  await page
    .getByRole("button", { name: "已排除 1 个节点，点击还原", exact: true })
    .click();
  await page.getByRole("button", { name: "分层", exact: true }).click();
  await page.getByRole("button", { name: "力导向", exact: true }).click();
  await page.getByRole("button", { name: "停放", exact: true }).click();
  await expect(page.getByText(/布局已停放：/)).toBeVisible();
  await page.getByRole("button", { name: "恢复", exact: true }).click();
  await page.getByRole("button", { name: "参数", exact: true }).click();
  await expect(page.getByText("物理与展开参数", { exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByText("物理与展开参数", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "一键展开", exact: true }).click();
  await expect(
    page.getByText("全图展开完成：新增 1 人 · 1 条关注边 · 互查命中 0 条", {
      exact: true,
    }),
  ).toBeVisible();
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "导出图片", exact: true }).click();
  expect((await download).suggestedFilename()).toContain("sight-关系图");
  const keyword = page.getByPlaceholder("输入关键词，跨平台搜索用户生成关系图");
  await keyword.fill("新关键词");
  await page.getByPlaceholder("图谱名称，留空则用关键词").fill("新图谱");
  await page.getByRole("button", { name: "生成关系图", exact: true }).click();
  await expect(
    page.getByText("已保存为「新关键词」，可在侧边栏随时调出", { exact: true }),
  ).toBeVisible();
  expect(errors).toEqual([]);
});
test("graph batch face scan button and long-press marquee selection bar", async ({
  page,
}) => {
  await page.goto("/#/graph");
  await expect(page.locator("canvas")).toBeVisible();

  // 1. 工具栏「自动收集人脸并比对」按钮
  await page
    .getByRole("button", { name: "自动收集人脸并比对", exact: true })
    .click();
  await expect(
    page.getByText(/自动人脸收集比对完成：扫描 3 个节点 \/ 4 张媒体，新提 3 张人像，发现 面部同人 1/),
  ).toBeVisible();

  // 2. 在图中长按鼠标左键拖动框选节点（切分层布局确保节点静止且覆盖全画布）
  await page.getByRole("button", { name: "分层", exact: true }).click();
  const canvasBox = await page.locator("canvas").boundingBox();
  expect(canvasBox).not.toBeNull();
  const x1 = canvasBox!.x + 8;
  const y1 = canvasBox!.y + 8;
  const x2 = canvasBox!.x + canvasBox!.width - 8;
  const y2 = canvasBox!.y + canvasBox!.height - 8;

  await page.mouse.move(x1, y1);
  await page.mouse.down();
  await page.waitForTimeout(380);
  await page.mouse.move(x2, y2, { steps: 6 });
  await expect(page.getByTestId("vg-marquee-box")).toBeVisible();
  await page.mouse.up();

  // 验证长按框选松开后不会粘滞拖动状态：移动鼠标画布不偏移
  const beforeMove = await page.evaluate(() => {
    const chart = (window as unknown as {
      __vgChart: {
        getModel: () => { getSeriesByIndex: (i: number) => unknown };
        getViewOfSeriesModel: (m: unknown) => {
          _mainGroup: { x: number; y: number; scaleX: number };
          _controller?: { _dragging?: boolean };
        };
      };
    }).__vgChart;
    const view = chart.getViewOfSeriesModel(chart.getModel().getSeriesByIndex(0));
    return {
      dragging: Boolean(view._controller?._dragging),
      x: view._mainGroup.x,
      y: view._mainGroup.y,
      scale: view._mainGroup.scaleX,
    };
  });
  expect(beforeMove.dragging).toBe(false);
  await page.mouse.move(x1 + 120, y1 + 120, { steps: 4 });
  const afterMove = await page.evaluate(() => {
    const chart = (window as unknown as {
      __vgChart: {
        getModel: () => { getSeriesByIndex: (i: number) => unknown };
        getViewOfSeriesModel: (m: unknown) => {
          _mainGroup: { x: number; y: number; scaleX: number };
        };
      };
    }).__vgChart;
    const view = chart.getViewOfSeriesModel(chart.getModel().getSeriesByIndex(0));
    return { x: view._mainGroup.x, y: view._mainGroup.y, scale: view._mainGroup.scaleX };
  });
  expect(Math.abs(afterMove.x - beforeMove.x)).toBeLessThan(0.5);
  expect(Math.abs(afterMove.y - beforeMove.y)).toBeLessThan(0.5);

  // 浮栏展示已选中节点，并支持批量操作（展开选中 / 不看选中 / 取消）
  const selBar = page.getByRole("toolbar", { name: "框选节点批量操作" });
  await expect(selBar).toBeVisible();
  await expect(selBar.getByText(/已选中 \d+ 个节点/)).toBeVisible();
  await selBar.getByRole("button", { name: "展开选中", exact: true }).click();
  await expect(
    page.getByText(/全图展开完成：新增 1 人 · 1 条关注边/),
  ).toBeVisible();
  await selBar.getByRole("button", { name: "不看选中", exact: true }).click();
  await expect(selBar).toHaveCount(0);
  await expect(page.getByRole("button", { name: /已排除 \d+ 个节点，点击还原/ })).toBeVisible();

  // 验证力导向缩小+停放状态下隐藏/还原节点不会把图或节点突然放大
  await page.getByRole("button", { name: /已排除 \d+ 个节点，点击还原/ }).click();
  await page.getByRole("button", { name: "力导向", exact: true }).click();
  await page.mouse.move(canvasBox!.x + canvasBox!.width / 2, canvasBox!.y + canvasBox!.height / 2);
  for (let i = 0; i < 4; i++) await page.mouse.wheel(0, 120);
  await page.getByRole("button", { name: "停放", exact: true }).click();
  const scaleBefore = await page.evaluate(() => {
    const chart = (window as unknown as {
      __vgChart: {
        getModel: () => { getSeriesByIndex: (i: number) => { option: { zoom?: number } } };
        getViewOfSeriesModel: (m: unknown) => { _mainGroup: { scaleX: number } };
      };
    }).__vgChart;
    const sm = chart.getModel().getSeriesByIndex(0);
    return { zoom: sm.option.zoom || 1, mgScale: chart.getViewOfSeriesModel(sm)._mainGroup.scaleX };
  });
  await clickNode(page, graphNode("netease", "1", "示例"));
  await page.getByRole("button", { name: "不看", exact: true }).click();
  const scaleAfter = await page.evaluate(() => {
    const chart = (window as unknown as {
      __vgChart: {
        getModel: () => { getSeriesByIndex: (i: number) => { option: { zoom?: number } } };
        getViewOfSeriesModel: (m: unknown) => { _mainGroup: { scaleX: number } };
      };
    }).__vgChart;
    const sm = chart.getModel().getSeriesByIndex(0);
    return { zoom: sm.option.zoom || 1, mgScale: chart.getViewOfSeriesModel(sm)._mainGroup.scaleX };
  });
  expect(Math.abs(scaleAfter.zoom - scaleBefore.zoom)).toBeLessThan(0.01);
  expect(Math.abs(scaleAfter.mgScale - scaleBefore.mgScale)).toBeLessThan(0.01);
});
test("graph interrupt current tasks aborts running face scan and search", async ({
  page,
}) => {
  await page.goto("/#/graph");
  await expect(page.locator("canvas")).toBeVisible();

  // 1. 中断正在执行的批量人脸收集比对
  let cancelledJobId = "";
  await page.route("**/api/face/scan/batch", (route) =>
    route.fulfill({
      json: {
        code: 200,
        data: {
          job_id: "face_slow_job",
          node_id: "__batch__",
          status: "running",
          stage: "正在采集「示例」的头像与作品并提取人像 (1/3)…",
          progress: { done_nodes: 0, total_nodes: 3, extracted_faces: 0, processed_media: 0 },
        },
      },
    }),
  );
  await page.route("**/api/face/scan/jobs/face_slow_job", (route) =>
    route.fulfill({
      json: {
        code: 200,
        data: {
          job_id: "face_slow_job",
          node_id: "__batch__",
          status: "running",
          stage: "正在采集「示例」的头像与作品并提取人像 (1/3)…",
          progress: { done_nodes: 1, total_nodes: 3, extracted_faces: 1, processed_media: 2 },
        },
      },
    }),
  );
  await page.route("**/api/face/scan/jobs/face_slow_job/cancel", (route) => {
    cancelledJobId = "face_slow_job";
    return route.fulfill({
      json: {
        code: 200,
        data: {
          job_id: "face_slow_job",
          node_id: "__batch__",
          status: "cancelled",
          stage: "批量人脸扫描任务已中断",
        },
      },
    });
  });

  await page.getByRole("button", { name: "自动收集人脸并比对", exact: true }).click();
  const abortBtn = page.getByRole("button", { name: "中断当前任务", exact: true });
  await expect(abortBtn).toBeVisible();
  await abortBtn.click();
  await expect(abortBtn).toHaveCount(0);
  await expect(page.getByText("已中断当前任务：自动人脸收集比对", { exact: true })).toBeVisible();
  expect(cancelledJobId).toBe("face_slow_job");

  // 2. 中断进行中的跨平台搜索（不破坏原有图谱）
  const searchGate: { release: () => void } = { release: () => {} };
  await page.route("**/api/graph/search?*", async (route) => {
    await new Promise<void>((resolve) => {
      searchGate.release = resolve;
    });
    await route.abort("failed").catch(() => {});
  });

  const keyword = page.getByPlaceholder("输入关键词，跨平台搜索用户生成关系图");
  await keyword.fill("慢平台关键词");
  await page.getByRole("button", { name: "生成关系图", exact: true }).click();
  const stopSearchBtn = page.getByRole("button", { name: "中断搜索", exact: true });
  await expect(stopSearchBtn).toBeVisible();
  await stopSearchBtn.click();
  searchGate.release();
  await expect(stopSearchBtn).toHaveCount(0);
  await expect(page.getByText("已中断跨平台搜索", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "生成关系图", exact: true })).toBeEnabled();
});
test("graph expand big-V switch toggles whether celebrity nodes are expanded", async ({
  page,
}) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(e.message));
  const enqueuedUids: string[][] = [];
  await page.route("**/api/graph/saved/1", (route) =>
    route.fulfill({
      json: {
        code: 200,
        data: {
          id: 1,
          name: "含大V图谱",
          keyword: "示例",
          data: {
            keyword: "示例",
            platforms: ["netease", "bilibili"],
            nodes: [
              { id: "keyword", platform: "keyword", uid: "", nickname: "示例" },
              { id: "netease:1", platform: "netease", uid: "1", nickname: "普通号", fans: 50 },
              { id: "bilibili:99", platform: "bilibili", uid: "99", nickname: "百万大V", fans: 1200000, verified: true },
            ],
            edges: [
              { source: "keyword", target: "netease:1", relation: "hit" },
              { source: "keyword", target: "bilibili:99", relation: "hit" },
            ],
          },
        },
      },
    }),
  );
  await page.route("**/api/graph/expand/enqueue", async (route) => {
    const body = route.request().postDataJSON() as { items?: Array<{ uid: string }> };
    enqueuedUids.push((body.items || []).map((i) => i.uid));
    await route.fallback();
  });

  await page.goto("/#/graph");
  await expect(page.locator("canvas")).toBeVisible();

  const toggle = page.getByLabel("展开大V", { exact: true });
  await expect(toggle).toBeVisible();
  await expect(toggle).not.toBeChecked();

  // 默认关闭：一键展开跳过大V（只含 uid "1"）
  await page.getByRole("button", { name: "一键展开", exact: true }).click();
  await expect(page.getByText(/全图展开完成/)).toBeVisible();
  expect(enqueuedUids[0]).toEqual(["1"]);

  // 开启「展开大V」开关后：再次一键展开会把大V（uid "99"）入队（同时也会展开首轮新增的普通邻居 "4"）
  await toggle.click();
  await expect(toggle).toBeChecked();
  await page.getByRole("button", { name: "一键展开", exact: true }).click();
  await expect(page.getByText(/全图展开完成/)).toBeVisible();
  expect(enqueuedUids[1]).toContain("99");
  expect(errors).toEqual([]);
});
