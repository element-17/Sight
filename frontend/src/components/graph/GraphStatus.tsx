import { classNames } from "../../classes";
import Icon from "../ui/Icon";
import styles from "../ViewGraph.module.css";
import type { GraphScope } from "./scope";
const cx = classNames(styles);

export function GraphStatus({ scope }: { scope: GraphScope }) {
  const {
    taskText,
    hasRunningTask,
    stripItems,
    openCookieConfig,
    dismissStatus,
    abortCurrentTasks,
  } = scope;

  if (!taskText && !hasRunningTask && !stripItems.length) return null;

  return (
    <div className={cx("vg-status card")}>
      {taskText || hasRunningTask ? (
        <div className={cx("vg-status-task-wrap")}>
          <div className={cx("vg-status-task")} role="status">
            <span className={cx("spinner spinner-sm")} aria-hidden="true"></span>
            <span>{taskText || "当前有后台任务正在执行…"}</span>
          </div>
          {hasRunningTask ? (
            <button
              type="button"
              title="立即中断当前所有进行中的搜索、展开、人脸采集比对或重标任务"
              className={cx("btn btn-sm vg-btn-abort vg-status-abort")}
              onClick={() => {
                abortCurrentTasks();
              }}
            >
              <Icon name="square" size={11}></Icon>
              {" 中断当前任务"}
            </button>
          ) : null}
        </div>
      ) : null}
      {stripItems.length ? (
        <div className={cx("vg-status-msgs")}>
          {stripItems.map((it) => (
            <span
              key={it.key}
              title={it.platform ? "点击跳转登录或配置该平台账号" : ""}
              className={cx("vg-status-item", [
                it.kind,
                { clickable: it.platform },
              ])}
              onClick={() => {
                it.platform && openCookieConfig(it.platform);
              }}
            >
              <span
                style={{ background: it.color }}
                className={cx("vg-chip-dot")}
              ></span>
              <span>{it.text}</span>
              {it.platform ? (
                <button
                  type="button"
                  className={cx("vg-status-action")}
                  onClick={(event) => {
                    event.stopPropagation();
                    openCookieConfig(it.platform);
                  }}
                >
                  {"去登录"}
                </button>
              ) : null}
              <button
                type="button"
                title="隐藏该提示"
                aria-label="隐藏该提示"
                className={cx("vg-status-x")}
                onClick={(event) => {
                  event.stopPropagation();
                  dismissStatus(it.key);
                }}
              >
                <Icon name="x" size={9}></Icon>
              </button>
            </span>
          ))}
        </div>
      ) : null}
    </div>
  );
}
