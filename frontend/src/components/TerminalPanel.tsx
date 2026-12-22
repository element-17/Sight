import { Fragment, useEffect, useId, useRef, useState } from "react";
import { useShallow } from "zustand/react/shallow";
import { api, errorMessage } from "../api";
import { classNames } from "../classes";
import { useLogs } from "../hooks/useLogs";
import { platformColor, platformName } from "../platforms";
import {
  queueSummary,
  refreshQueues,
  setTerminalTab,
  toggleTerminal,
  useAppStore,
} from "../store";
import type { ExpandTask, LogEntry, LogLevel, QueueStatus } from "../types";
import styles from "./TerminalPanel.module.css";
import Icon from "./ui/Icon";

const cx = classNames(styles);

type LevelMode = "standard" | "warn" | "error" | "all";

const LEVEL_TAGS: Record<LogLevel, string> = {
  debug: "DBG",
  info: "INF",
  success: "OK ",
  warn: "WRN",
  error: "ERR",
};

function normalizeLevel(raw?: string): LogLevel {
  const lv = (raw || "info").trim().toLowerCase();
  if (lv === "debug" || lv === "trace") return "debug";
  if (lv === "success" || lv === "ok") return "success";
  if (lv === "warn" || lv === "warning") return "warn";
  if (lv === "error" || lv === "err" || lv === "critical" || lv === "fatal")
    return "error";
  return "info";
}

function sourceColor(source?: string): string {
  const src = (source || "").trim();
  if (!src) return "#8b93a1";
  if (src.startsWith("fetch:")) return platformColor(src.slice("fetch:".length));
  if (src.startsWith("platform."))
    return platformColor(src.slice("platform.".length));
  if (src === "agent" || src.startsWith("agent.")) return "#c084fc";
  if (src.startsWith("service.")) return "#38bdf8";
  if (src.startsWith("route.")) return "#60a5fa";
  if (src === "http") return "#7dd3fc";
  if (src === "startup" || src === "system" || src === "data" || src.startsWith("data."))
    return "#94a3b8";
  return platformColor(src);
}

function legacyCopy(text: string): boolean {
  const previousFocus =
    document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const field = Object.assign(document.createElement("textarea"), { value: text });
  field.setAttribute("readonly", "");
  field.style.cssText = "position:fixed;inset-block-start:0;opacity:0";
  document.body.append(field);
  field.select();
  try {
    return typeof document.execCommand === "function"
      ? document.execCommand("copy")
      : false;
  } catch {
    return false;
  } finally {
    field.remove();
    previousFocus?.focus({ preventScroll: true });
  }
}

export default function TerminalPanel() {
  const state = useAppStore(
      useShallow((s) => ({
        terminalOpen: s.terminalOpen,
        terminalTab: s.terminalTab,
        queues: s.queues,
      })),
    ),
    tab = state.terminalTab;
  const { entries, paused, setPaused, clearLogs } = useLogs();
  const filterId = useId();
  const [filter, setFilter] = useState(""),
    [levelMode, setLevelMode] = useState<LevelMode>("standard"),
    [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle"),
    [copyNotice, setCopyNotice] = useState(""),
    [unread, setUnread] = useState(0),
    [resuming, setResuming] = useState(""),
    [stoppingQueue, setStoppingQueue] = useState(false),
    [resumeError, setResumeError] = useState("");

  const logBox = useRef<HTMLDivElement>(null),
    pinned = useRef(true),
    previous = useRef<LogEntry[]>([]),
    copyTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined),
    lastCopyAnnouncement = useRef(""),
    alive = useRef(true);

  let errorCount = 0;
  let warnCount = 0;
  let debugCount = 0;
  for (const e of entries) {
    const lv = normalizeLevel(e.level);
    if (lv === "error") errorCount++;
    else if (lv === "warn") warnCount++;
    else if (lv === "debug") debugCount++;
  }

  const keyword = filter.trim().toLowerCase();
  const filteredEntries = entries.filter((e) => {
    const lv = normalizeLevel(e.level);
    if (levelMode === "standard" && lv === "debug") return false;
    if (levelMode === "warn" && lv !== "warn" && lv !== "error") return false;
    if (levelMode === "error" && lv !== "error") return false;
    if (!keyword) return true;
    return (
      e.text.toLowerCase().includes(keyword) ||
      (e.source || "").toLowerCase().includes(keyword) ||
      lv.includes(keyword)
    );
  });

  function scrollToBottom() {
    const el = logBox.current;
    if (el) el.scrollTop = el.scrollHeight;
    pinned.current = true;
    setUnread(0);
  }
  function onScroll() {
    const el = logBox.current;
    if (!el) return;
    pinned.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
    if (pinned.current) setUnread(0);
  }
  useEffect(() => {
    const last = previous.current.at(-1);
    if (pinned.current) scrollToBottom();
    else if (last)
      setUnread(
        (n) =>
          n +
          entries.filter((e) => e.boot === last.boot && e.seq > last.seq)
            .length,
      );
    previous.current = entries;
  }, [entries]);
  useEffect(() => {
    if (state.terminalOpen && pinned.current) scrollToBottom();
  }, [state.terminalOpen, tab, levelMode]);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
      clearTimeout(copyTimer.current);
    };
  }, []);

  function announceCopy(ok: boolean, detail?: string) {
    clearTimeout(copyTimer.current);
    let msg = ok ? "已复制" : detail || "复制失败";
    if (msg === lastCopyAnnouncement.current) msg += "\u00A0";
    lastCopyAnnouncement.current = msg;
    setCopyState(ok ? "copied" : "failed");
    setCopyNotice(msg);
    copyTimer.current = setTimeout(() => {
      if (!alive.current) return;
      setCopyState("idle");
      setCopyNotice("");
    }, ok ? 1800 : 2800);
  }

  async function copyLogs() {
    const payload = filteredEntries
      .map((e) => {
        const lv = normalizeLevel(e.level);
        const src = e.source || "system";
        return `[${e.ts}] [${LEVEL_TAGS[lv].trim()}] [${src}] ${e.text}`;
      })
      .join("\n");
    if (!payload) {
      announceCopy(false, "当前无可复制的日志");
      return;
    }
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(payload);
      } else if (!legacyCopy(payload)) {
        throw new Error("浏览器未授予剪贴板权限");
      }
      if (!alive.current) return;
      announceCopy(true);
    } catch (e) {
      if (legacyCopy(payload)) {
        if (!alive.current) return;
        announceCopy(true);
        return;
      }
      if (!alive.current) return;
      announceCopy(false, "复制失败：" + errorMessage(e));
    }
  }

  const summary = queueSummary(state.queues);
  async function resumeQueue(platform: string) {
    setResuming(platform || "all");
    try {
      await api.post("/graph/expand/resume", platform ? { platform } : {});
      await refreshQueues();
      if (alive.current) setResumeError("");
    } catch (e) {
      if (alive.current) setResumeError("恢复失败：" + errorMessage(e));
    } finally {
      if (alive.current) setResuming("");
    }
  }
  async function stopAllQueues() {
    setStoppingQueue(true);
    try {
      await api.post("/graph/expand/stop", { all: true });
      await refreshQueues();
      if (alive.current) setResumeError("");
    } catch (e) {
      if (alive.current) setResumeError("中断队列失败：" + errorMessage(e));
    } finally {
      if (alive.current) setStoppingQueue(false);
    }
  }
  function queueState(q: QueueStatus) {
    if (q.paused)
      return { label: "已熔断", cls: "st-paused", title: q.pause_reason };
    if (q.running > 0)
      return { label: `运行中 ×${q.running}`, cls: "st-running", title: "" };
    if (q.pending > 0)
      return { label: `排队 ${q.pending}`, cls: "st-pending", title: "" };
    return { label: "空闲", cls: "st-idle", title: "" };
  }
  function accText(t: ExpandTask) {
    const parts = [];
    if (t.account_map) {
      if (t.account_map.follows?.length)
        parts.push(`关注←${t.account_map.follows.join("、")}`);
      if (t.account_map.followers?.length)
        parts.push(`粉丝←${t.account_map.followers.join("、")}`);
      if (t.account_map.intercheck?.length)
        parts.push(`互查←${t.account_map.intercheck.join("、")}`);
      if (parts.length) return parts.join(" · ");
    }
    return t.accounts?.length ? t.accounts.join("、") : "分配账号中…";
  }
  function showQueueLogs() {
    setTerminalTab("logs");
    setFilter("expand");
    setLevelMode("all");
  }

  return (
    <>
      <aside
        aria-label="运行日志与任务队列面板"
        className={cx("terminal-panel", { open: state.terminalOpen })}
      >
        <div className={cx("terminal-inner")}>
          <div className={cx("terminal-head")}>
            <div className={cx("terminal-tabs")}>
              <button
                type="button"
                className={cx("t-tab", { active: tab === "logs" })}
                onClick={() => {
                  setTerminalTab("logs");
                }}
              >
                {" 运行日志 "}
                {errorCount > 0 ? (
                  <span className={cx("tab-badge err")}>{errorCount}</span>
                ) : null}
              </button>
              <button
                type="button"
                className={cx("t-tab", {
                  active: tab === "queue",
                  warn: summary.paused > 0,
                })}
                onClick={() => {
                  setTerminalTab("queue");
                }}
              >
                {" 任务队列 "}
                {summary.busy > 0 ? (
                  <span className={cx("tab-badge")}>{summary.busy}</span>
                ) : summary.paused > 0 ? (
                  <span className={cx("tab-badge err")}>{"!"}</span>
                ) : null}
              </button>
            </div>
            <button
              type="button"
              title="收起面板"
              aria-label="收起面板"
              className={cx("t-close")}
              onClick={() => {
                toggleTerminal(false);
              }}
            >
              <Icon name="x" size={14}></Icon>
            </button>
          </div>
          {tab === "logs" ? (
            <Fragment>
              <div className={cx("terminal-toolbar")}>
                <label htmlFor={filterId} className={cx("visually-hidden")}>
                  过滤日志关键字或来源模块
                </label>
                <input
                  id={filterId}
                  value={filter}
                  type="text"
                  placeholder="过滤：模块 / 平台 / 关键字…"
                  className={cx("t-filter")}
                  onChange={(event) => {
                    setFilter(event.currentTarget.value);
                  }}
                ></input>
                <button
                  type="button"
                  title={paused ? "已暂停接收，点击恢复" : "接收中，点击暂停"}
                  aria-label={paused ? "恢复接收日志" : "暂停接收日志"}
                  aria-pressed={paused}
                  className={cx("t-btn", { on: !paused })}
                  onClick={() => {
                    setPaused(!paused);
                  }}
                >
                  <Icon name={paused ? "play" : "pause"} size={13}></Icon>
                </button>
                <button
                  type="button"
                  title="清屏（仅本地显示）"
                  aria-label="清空当前显示的日志"
                  className={cx("t-btn")}
                  onClick={() => {
                    clearLogs();
                  }}
                >
                  <Icon name="trash" size={13}></Icon>
                </button>
                <span className={cx("copy-wrap")}>
                  <button
                    type="button"
                    title={
                      copyState === "copied"
                        ? "已复制"
                        : copyState === "failed"
                          ? copyNotice.trim()
                          : "复制当前显示的日志"
                    }
                    aria-label="复制当前显示的日志"
                    data-copied={copyState === "copied" ? "" : undefined}
                    data-failed={copyState === "failed" ? "" : undefined}
                    className={cx("t-btn", {
                      on: copyState === "copied",
                      "btn-err": copyState === "failed",
                    })}
                    onClick={() => {
                      void copyLogs();
                    }}
                  >
                    <Icon
                      name={copyState === "copied" ? "check" : "copy"}
                      size={13}
                    ></Icon>
                  </button>
                  <span
                    role="status"
                    className={cx("copy-status", {
                      visible: Boolean(copyNotice),
                      err: copyState === "failed",
                    })}
                  >
                    {copyNotice}
                  </span>
                </span>
              </div>
              <div
                role="group"
                aria-label="日志级别过滤"
                className={cx("level-bar")}
              >
                <button
                  type="button"
                  aria-pressed={levelMode === "standard"}
                  className={cx("lv-chip", { active: levelMode === "standard" })}
                  onClick={() => setLevelMode("standard")}
                >
                  {"常规"}
                </button>
                <button
                  type="button"
                  aria-pressed={levelMode === "warn"}
                  className={cx("lv-chip chip-warn", {
                    active: levelMode === "warn",
                  })}
                  onClick={() => setLevelMode("warn")}
                >
                  {"警告+"}
                  {warnCount + errorCount > 0 ? (
                    <span className={cx("chip-count")}>
                      {warnCount + errorCount}
                    </span>
                  ) : null}
                </button>
                <button
                  type="button"
                  aria-pressed={levelMode === "error"}
                  className={cx("lv-chip chip-err", {
                    active: levelMode === "error",
                  })}
                  onClick={() => setLevelMode("error")}
                >
                  {"仅错误"}
                  {errorCount > 0 ? (
                    <span className={cx("chip-count")}>{errorCount}</span>
                  ) : null}
                </button>
                <button
                  type="button"
                  aria-pressed={levelMode === "all"}
                  className={cx("lv-chip chip-dbg", {
                    active: levelMode === "all",
                  })}
                  onClick={() => setLevelMode("all")}
                >
                  {"含调试"}
                  {debugCount > 0 ? (
                    <span className={cx("chip-count")}>{debugCount}</span>
                  ) : null}
                </button>
              </div>
              <div
                ref={logBox}
                className={cx("log-box")}
                onScroll={() => {
                  onScroll();
                }}
              >
                {!filteredEntries.length ? (
                  <div className={cx("log-empty")}>
                    {filter
                      ? "没有匹配的日志"
                      : levelMode === "standard" && debugCount > 0
                        ? `当前有 ${debugCount} 条调试日志已折叠，点击「含调试」查看`
                        : levelMode === "error" || levelMode === "warn"
                          ? "当前筛选级别下暂无日志"
                          : "暂无日志，触发一次数据刷新试试"}
                  </div>
                ) : null}
                {filteredEntries.map((e) => {
                  const lv = normalizeLevel(e.level);
                  const src = e.source || "";
                  const showSrc =
                    Boolean(src) && src !== "console" && src !== "stderr";
                  return (
                    <div key={e.seq} className={cx("log-line", `lv-${lv}`)}>
                      <span className={cx("log-ts")}>{e.ts}</span>
                      <span className={cx("log-lv", `lv-tag-${lv}`)}>
                        {LEVEL_TAGS[lv]}
                      </span>
                      {showSrc ? (
                        <span
                          style={{ color: sourceColor(src) }}
                          className={cx("log-src")}
                        >
                          {src}
                        </span>
                      ) : null}
                      <span className={cx("log-text")}>{e.text}</span>
                    </div>
                  );
                })}
              </div>
              {unread > 0 ? (
                <button
                  type="button"
                  className={cx("new-badge")}
                  onClick={() => {
                    scrollToBottom();
                  }}
                >
                  {" ↓ "}
                  {unread}
                  {" 条新日志 "}
                </button>
              ) : null}
            </Fragment>
          ) : (
            <Fragment>
              <div className={cx("queue-summary")}>
                <span>
                  {"排队 "}
                  <b className={cx({ hot: summary.pending > 0 })}>
                    {summary.pending}
                  </b>
                </span>
                <span>
                  {"执行中 "}
                  <b className={cx({ hot: summary.running > 0 })}>
                    {summary.running}
                  </b>
                </span>
                <span>
                  {"熔断 "}
                  <b className={cx({ err: summary.paused > 0 })}>
                    {summary.paused}
                  </b>
                </span>
                <div className={cx("queue-summary-actions")}>
                  {summary.busy > 0 ? (
                    <button
                      type="button"
                      disabled={stoppingQueue}
                      title="中断所有排队与执行中的展开任务"
                      className={cx("t-btn stop-all")}
                      onClick={() => {
                        void stopAllQueues();
                      }}
                    >
                      <Icon name="square" size={11}></Icon>
                      {stoppingQueue ? " 中断中… " : " 中断队列 "}
                    </button>
                  ) : null}
                  {summary.paused > 0 ? (
                    <button
                      type="button"
                      disabled={resuming === "all"}
                      className={cx("t-btn resume-all")}
                      onClick={() => {
                        resumeQueue("");
                      }}
                    >
                      <Icon name="refresh" size={13}></Icon>
                      {" 全部恢复 "}
                    </button>
                  ) : null}
                </div>
              </div>
              {resumeError ? (
                <div className={cx("log-line lv-error")}>
                  <span className={cx("log-text")}>{resumeError}</span>
                </div>
              ) : null}
              <div className={cx("queue-list")}>
                {state.queues.map((q) => (
                  <Fragment key={q.platform}>
                    <div className={cx("queue-row")}>
                      <span
                        style={{ background: platformColor(q.platform) }}
                        className={cx("q-dot")}
                      ></span>
                      <span className={cx("q-name")}>
                        {platformName(q.platform)}
                      </span>
                      <span
                        title={queueState(q).title}
                        className={cx("q-state", queueState(q).cls)}
                      >
                        {queueState(q).label}
                      </span>
                      <span
                        title={`账号池 ${q.accounts} 个 · 任务间隔 ${q.interval}s`}
                        className={cx("q-meta")}
                      >
                        {q.accounts}
                        {" 账号 "}
                      </span>
                      {q.paused ? (
                        <button
                          type="button"
                          disabled={resuming === q.platform}
                          title="解除熔断，恢复该平台队列"
                          aria-label={`恢复${platformName(q.platform)}队列`}
                          className={cx("t-btn")}
                          onClick={() => {
                            resumeQueue(q.platform);
                          }}
                        >
                          <Icon name="refresh" size={13}></Icon>
                        </button>
                      ) : null}
                    </div>
                    {q.running_tasks?.length || q.pending_tasks?.length ? (
                      <div className={cx("q-tasks")}>
                        {(q.running_tasks || []).map((t) => (
                          <div
                            key={`r${t.id}`}
                            className={cx("q-task q-task-run")}
                          >
                            <span className={cx("spinner spinner-sm")}></span>
                            <span
                              title={`${t.nickname || t.uid}（${q.platform}:${t.uid}）`}
                              className={cx("q-task-name")}
                            >
                              {t.nickname || t.uid}
                            </span>
                            <span
                              title={accText(t)}
                              className={cx("q-task-acc")}
                            >
                              {accText(t)}
                            </span>
                          </div>
                        ))}
                        {(q.pending_tasks || []).map((t) => (
                          <div key={`p${t.id}`} className={cx("q-task")}>
                            <Icon name="clock" size={11}></Icon>
                            <span
                              title={`${t.nickname || t.uid}（${q.platform}:${t.uid}）`}
                              className={cx("q-task-name")}
                            >
                              {t.nickname || t.uid}
                            </span>
                          </div>
                        ))}
                        {q.pending > (q.pending_tasks?.length || 0) ? (
                          <div className={cx("q-task q-task-more")}>
                            {" …还有 "}
                            {q.pending - (q.pending_tasks?.length || 0)}
                            {" 个在排队 "}
                          </div>
                        ) : null}
                      </div>
                    ) : null}
                  </Fragment>
                ))}
                {!state.queues.length ? (
                  <div className={cx("log-empty")}>{"队列状态加载中…"}</div>
                ) : null}
              </div>
              <div className={cx("queue-hint")}>
                {
                  " 熔断 = 平台队列连续失败 5 次后自动暂停；配置 Cookie 后可点恢复。 "
                }
                <a
                  href="#"
                  onClick={(event) => {
                    event.preventDefault();
                    showQueueLogs();
                  }}
                >
                  {"查看相关日志 →"}
                </a>
              </div>
            </Fragment>
          )}
        </div>
      </aside>
    </>
  );
}
