import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import TerminalPanel from "../../src/components/TerminalPanel";
import { useAppStore } from "../../src/store";

const ok = (data: unknown) => new Response(JSON.stringify({ code: 200, data }));

class SilentEventSource {
  static CLOSED = 2;
  readyState = 0;
  onmessage: ((event: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  onopen: (() => void) | null = null;
  close = vi.fn(() => {
    this.readyState = 2;
  });
  constructor(public url: string) {}
}

describe("TerminalPanel level filters and copy", () => {
  beforeEach(() => {
    useAppStore.setState({ terminalOpen: true, terminalTab: "logs", queues: [] });
    vi.stubGlobal("EventSource", SilentEventSource);
    vi.stubGlobal(
      "fetch",
      vi.fn(() =>
        Promise.resolve(
          ok({
            entries: [
              {
                seq: 1,
                boot: "b1",
                ts: "12-22 22:00:01",
                level: "debug",
                source: "platform.douyin",
                text: "快照命中 12 条",
              },
              {
                seq: 2,
                boot: "b1",
                ts: "12-22 22:00:02",
                level: "info",
                source: "service.timeline",
                text: "时间线构建完成",
              },
              {
                seq: 3,
                boot: "b1",
                ts: "12-22 22:00:03",
                level: "warn",
                source: "platform.bilibili",
                text: "频率限制 (-799) 重试",
              },
              {
                seq: 4,
                boot: "b1",
                ts: "12-22 22:00:04",
                level: "error",
                source: "agent",
                text: "模型请求超时",
              },
            ],
            last_seq: 4,
          }),
        ),
      ),
    );
  });

  it("hides debug logs by default and switches level modes cleanly", async () => {
    render(<TerminalPanel />);

    await screen.findByText("时间线构建完成");
    expect(screen.queryByText("快照命中 12 条")).not.toBeInTheDocument();
    expect(screen.getByText("频率限制 (-799) 重试")).toBeInTheDocument();
    expect(screen.getByText("模型请求超时")).toBeInTheDocument();

    // 切换至「仅错误」
    const errBtn = screen.getByRole("button", { name: /仅错误/ });
    fireEvent.click(errBtn);
    expect(errBtn).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText("模型请求超时")).toBeInTheDocument();
    expect(screen.queryByText("时间线构建完成")).not.toBeInTheDocument();
    expect(screen.queryByText("频率限制 (-799) 重试")).not.toBeInTheDocument();

    // 切换至「警告+」
    const warnBtn = screen.getByRole("button", { name: /警告\+/ });
    fireEvent.click(warnBtn);
    expect(screen.getByText("频率限制 (-799) 重试")).toBeInTheDocument();
    expect(screen.getByText("模型请求超时")).toBeInTheDocument();
    expect(screen.queryByText("时间线构建完成")).not.toBeInTheDocument();

    // 切换至「含调试」
    const dbgBtn = screen.getByRole("button", { name: /含调试/ });
    fireEvent.click(dbgBtn);
    expect(screen.getByText("快照命中 12 条")).toBeInTheDocument();

    // 按来源关键字过滤
    const input = screen.getByLabelText("过滤日志关键字或来源模块");
    fireEvent.change(input, { target: { value: "platform.douyin" } });
    expect(screen.getByText("快照命中 12 条")).toBeInTheDocument();
    expect(screen.queryByText("模型请求超时")).not.toBeInTheDocument();
  });

  it("copies formatted logs and announces status via live region", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    render(<TerminalPanel />);
    await screen.findByText("时间线构建完成");

    const copyBtn = screen.getByRole("button", { name: "复制当前显示的日志" });
    fireEvent.click(copyBtn);

    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    const copied = writeText.mock.calls[0][0] as string;
    expect(copied).toContain("[12-22 22:00:02] [INF] [service.timeline] 时间线构建完成");
    expect(copied).toContain("[12-22 22:00:04] [ERR] [agent] 模型请求超时");
    expect(copied).not.toContain("快照命中 12 条");

    const status = screen.getByRole("status");
    expect(status.textContent?.trim()).toBe("已复制");
  });
});
