import { useEffect, useRef, useState } from "react";
import { classNames } from "../../classes";
import Icon from "../ui/Icon";
import styles from "../ViewGraph.module.css";
import type { GraphController } from "./controller";
import { GraphNodeCard } from "./GraphNodeCard";
import type { GraphScope } from "./scope";
const cx = classNames(styles);

const LONG_PRESS_MS = 300;
const MOVE_CANCEL_PX = 6;

const LEGEND_ITEMS = [
  { color: "#1e9e55", kind: "thick", label: "互相关注" },
  { color: "#e5484d", kind: "solid", label: "跨平台完全同名" },
  { color: "#e5484d", kind: "dashed", label: "昵称相似" },
  { color: "#7c4dff", kind: "solid", label: "手动标记同人" },
  { color: "#e67e22", kind: "thick", label: "面部特征一致" },
  { color: "#14b8a6", kind: "dashed", label: "合照同框" },
  { color: "#3565e0", kind: "solid", label: "单向关注" },
  { color: "#9aa1ab", kind: "dot", label: "高粉 / 认证账号" },
] as const;

interface MarqueeRect {
  left: number;
  top: number;
  width: number;
  height: number;
  hits: string[];
}

export function GraphCanvas({
  scope,
  controller,
}: {
  scope: GraphScope;
  controller: GraphController;
}) {
  const {
    keyword,
    loading,
    error,
    result,
    lastSearched,
    linkSource,
    frozen,
    nodeCount,
    selectedCount,
    selectedSocialCount,
    expandBigV,
    bulk,
    faceBatch,
    remark,
    setLinkSource,
    clearSelection,
    expandSelectedNodes,
    scanSelectedFaces,
    remarkSelectedNodes,
    hideSelectedNodes,
    inspectSingleSelected,
    linkSelectedPair,
    abortSearch,
  } = scope;

  const containerEl = useRef<HTMLDivElement>(null);
  const stageEl = useRef<HTMLDivElement>(null);
  const [marquee, setMarquee] = useState<MarqueeRect | null>(null);
  const marqueeRef = useRef<MarqueeRect | null>(null);
  marqueeRef.current = marquee;

  useEffect(() => {
    let cancelled = false;
    queueMicrotask(() => {
      if (!cancelled && stageEl.current)
        void controller.mount(stageEl.current).catch((err) => {
          controller.error = String(err);
          controller.publish();
        });
    });
    return () => {
      cancelled = true;
      controller.dispose();
    };
  }, [controller]);

  // Esc 清空当前多选
  useEffect(() => {
    if (!selectedCount) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !marqueeRef.current) {
        controller.run(() => controller.clearSelection());
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [selectedCount, controller]);

  // 长按鼠标左键（300ms，或 Shift+左键拖拽）触发画布框选多节点
  useEffect(() => {
    const canvasHost = stageEl.current;
    if (!canvasHost) return;

    let pressTimer: ReturnType<typeof setTimeout> | undefined;
    let pressing = false;
    let active = false;
    let originX = 0;
    let originY = 0;
    let originClientX = 0;
    let originClientY = 0;

    const toLocal = (clientX: number, clientY: number) => {
      const box = canvasHost.getBoundingClientRect();
      return {
        x: Math.max(0, Math.min(box.width, clientX - box.left)),
        y: Math.max(0, Math.min(box.height, clientY - box.top)),
      };
    };

    const buildRect = (curX: number, curY: number): MarqueeRect => {
      const left = Math.min(originX, curX);
      const top = Math.min(originY, curY);
      const width = Math.abs(curX - originX);
      const height = Math.abs(curY - originY);
      const hits =
        width >= 4 || height >= 4
          ? controller.getNodesInRect({ left, top, width, height })
          : [];
      return { left, top, width, height, hits };
    };

    const stopLongPressTimer = () => {
      if (pressTimer !== undefined) {
        clearTimeout(pressTimer);
        pressTimer = undefined;
      }
    };

    const finishMarquee = (commit: boolean) => {
      stopLongPressTimer();
      pressing = false;
      if (!active) return;
      active = false;
      const finalRect = marqueeRef.current;
      setMarquee(null);
      controller.suppressCanvasClickUntil = Date.now() + 260;
      controller.cancelPointerInteraction();
      if (commit && finalRect && (finalRect.width >= 4 || finalRect.height >= 4)) {
        controller.run(() => controller.setSelectedNodes(finalRect.hits));
      }
    };

    const activateMarquee = () => {
      if (!pressing || active) return;
      if (!controller.result || !controller.nodeCount || controller.linkSource) {
        pressing = false;
        return;
      }
      active = true;
      controller.suppressCanvasClickUntil = Date.now() + 400;
      controller.cancelPointerInteraction();
      setMarquee({ left: originX, top: originY, width: 0, height: 0, hits: [] });
    };

    const onMouseDown = (event: MouseEvent) => {
      if (event.button !== 0) return;
      if (!controller.result || !controller.nodeCount || controller.linkSource)
        return;
      // 仅在画布本身上触发，避免影响悬浮按钮/卡片
      if (!canvasHost.contains(event.target as Node)) return;

      const local = toLocal(event.clientX, event.clientY);
      originX = local.x;
      originY = local.y;
      originClientX = event.clientX;
      originClientY = event.clientY;
      pressing = true;

      if (event.shiftKey) {
        event.stopPropagation();
        event.preventDefault();
        activateMarquee();
        return;
      }

      stopLongPressTimer();
      pressTimer = setTimeout(() => {
        pressTimer = undefined;
        activateMarquee();
      }, LONG_PRESS_MS);
    };

    const onWindowMouseMove = (event: MouseEvent) => {
      if (!pressing) return;
      if (!active) {
        const dx = event.clientX - originClientX;
        const dy = event.clientY - originClientY;
        if (Math.hypot(dx, dy) > MOVE_CANCEL_PX) {
          // 按下后立即移动：交给 ECharts 正常平移画布或拖拽节点
          stopLongPressTimer();
          pressing = false;
        }
        return;
      }
      event.stopPropagation();
      event.preventDefault();
      const local = toLocal(event.clientX, event.clientY);
      setMarquee(buildRect(local.x, local.y));
    };

    const onWindowMouseUp = (event: MouseEvent) => {
      if (!pressing) return;
      if (active) {
        event.stopPropagation();
        event.preventDefault();
        finishMarquee(true);
      } else {
        stopLongPressTimer();
        pressing = false;
      }
    };

    const onWindowKeyDown = (event: KeyboardEvent) => {
      if (active && event.key === "Escape") {
        event.stopPropagation();
        finishMarquee(false);
      }
    };

    const onWindowBlur = () => {
      if (pressing || active) finishMarquee(false);
    };

    const onWindowWheel = (event: WheelEvent) => {
      if (!active) return;
      event.stopPropagation();
      event.preventDefault();
    };

    canvasHost.addEventListener("mousedown", onMouseDown, true);
    window.addEventListener("mousemove", onWindowMouseMove, true);
    window.addEventListener("mouseup", onWindowMouseUp, true);
    window.addEventListener("keydown", onWindowKeyDown, true);
    window.addEventListener("wheel", onWindowWheel, { capture: true, passive: false });
    window.addEventListener("blur", onWindowBlur);

    return () => {
      stopLongPressTimer();
      if (active) controller.cancelPointerInteraction();
      canvasHost.removeEventListener("mousedown", onMouseDown, true);
      window.removeEventListener("mousemove", onWindowMouseMove, true);
      window.removeEventListener("mouseup", onWindowMouseUp, true);
      window.removeEventListener("keydown", onWindowKeyDown, true);
      window.removeEventListener("wheel", onWindowWheel, true);
      window.removeEventListener("blur", onWindowBlur);
    };
  }, [controller]);

  const hasPills = loading || frozen || !!linkSource || !!marquee;

  return (
    <div ref={containerEl} className={cx("vg-stage card")}>
      <div ref={stageEl} className={cx("vg-canvas")}></div>

      {marquee ? (
        <div
          className={cx("vg-marquee-overlay")}
          aria-hidden="true"
        >
          <div
            data-testid="vg-marquee-box"
            className={cx("vg-marquee-box")}
            style={{
              left: `${marquee.left}px`,
              top: `${marquee.top}px`,
              width: `${marquee.width}px`,
              height: `${marquee.height}px`,
            }}
          >
            <span className={cx("vg-marquee-count")}>
              {marquee.hits.length
                ? `已框选 ${marquee.hits.length} 个节点`
                : "拖动框选节点"}
            </span>
          </div>
        </div>
      ) : null}

      {!loading && !result && !error ? (
        <div className={cx("vg-note")}>
          <div className={cx("vg-empty-card")}>
            <div className={cx("vg-empty-hero")}>
              <span className={cx("vg-empty-icon")}>
                <Icon name="share2" size={22}></Icon>
              </span>
              <div>
                <p className={cx("vg-empty-title")}>
                  {"输入关键词生成跨平台用户关系图"}
                </p>
                <p className={cx("vg-empty-sub")}>
                  {
                    "点击平台标签旁的铅笔可设专属搜索词；在图中长按鼠标左键可框选多个节点批量展开、收集人脸比对或隐藏。"
                  }
                </p>
              </div>
            </div>
            <div className={cx("vg-legend-grid")}>
              {LEGEND_ITEMS.map((item) => (
                <div key={item.label} className={cx("vg-legend-item")}>
                  <span
                    className={cx("vg-legend-swatch", `swatch-${item.kind}`)}
                    style={{ color: item.color }}
                    aria-hidden="true"
                  ></span>
                  <span>{item.label}</span>
                </div>
              ))}
            </div>
          </div>
        </div>
      ) : !loading && !result && error ? (
        <div className={cx("vg-note vg-err")}>
          <Icon name="alert" size={22}></Icon>
          <p>{error}</p>
        </div>
      ) : !loading && result && !nodeCount ? (
        <div className={cx("vg-note")}>
          <Icon name="inbox" size={24}></Icon>
          <p>{"所有平台均无结果"}</p>
        </div>
      ) : null}

      {hasPills ? (
        <div className={cx("vg-pills-stack")}>
          {marquee ? (
            <div className={cx("vg-pill vg-pill-marquee")} role="status">
              <Icon name="grid" size={12}></Icon>
              {"框选模式：拖动鼠标框选节点，松开完成（Esc 取消）"}
            </div>
          ) : null}
          {loading ? (
            <div className={cx("vg-pill")}>
              <span className={cx("spinner spinner-sm")} aria-hidden="true"></span>
              <span role="status">
                {"正在跨平台搜索「"}
                {keyword || lastSearched}
                {"」…"}
              </span>
              <button
                type="button"
                aria-label="中断跨平台搜索"
                className={cx("vg-pill-abort")}
                onClick={() => {
                  abortSearch();
                }}
              >
                {"中断"}
              </button>
            </div>
          ) : null}
          {frozen ? (
            <div className={cx("vg-pill vg-pill-frozen")}>
              <Icon name="pause" size={12}></Icon>
              {
                "布局已停放：节点不再自动运动，可直接拖拽摆放；点击工具栏「恢复」继续收敛"
              }
            </div>
          ) : null}
          {linkSource ? (
            <div className={cx("vg-pill vg-pill-link")}>
              <Icon name="users" size={12}></Icon>
              {"标记同人「"}
              {linkSource.nickname}
              {"」：点击图中另一账号完成连线（点它自己取消）"}
              <button
                type="button"
                className={cx("vg-link-cancel")}
                onClick={() => {
                  setLinkSource(null);
                }}
              >
                {"取消"}
              </button>
            </div>
          ) : null}
        </div>
      ) : null}

      {selectedCount > 0 ? (
        <div
          role="toolbar"
          aria-label="框选节点批量操作"
          className={cx("vg-selbar card")}
        >
          <span className={cx("vg-selbar-badge")}>
            {"已选中 "}
            <b>{selectedCount}</b>
            {" 个节点"}
          </span>
          <span
            role="separator"
            aria-orientation="vertical"
            className={cx("vg-sep")}
          ></span>
          <button
            type="button"
            disabled={!selectedSocialCount}
            title={
              selectedSocialCount
                ? `展开所选 ${selectedSocialCount} 个支持社交关系的节点的关注与粉丝（${expandBigV ? "含大V节点" : "跳过大V节点"}）`
                : "所选节点均不支持社交展开"
            }
            className={cx("btn btn-sm btn-primary")}
            onClick={() => {
              void expandSelectedNodes();
            }}
          >
            {bulk.busy ? (
              <span className={cx("spinner spinner-sm")}></span>
            ) : (
              <Icon name="share2" size={12}></Icon>
            )}
            {" 展开选中"}
          </button>
          <button
            type="button"
            disabled={faceBatch.busy}
            title="自动采集所选节点的头像与作品图片，提取人脸特征并执行两两及全图比对"
            className={cx("btn btn-sm")}
            onClick={() => {
              void scanSelectedFaces();
            }}
          >
            {faceBatch.busy ? (
              <span className={cx("spinner spinner-sm")}></span>
            ) : (
              <Icon name="scan" size={12}></Icon>
            )}
            {faceBatch.busy
              ? `提脸中 (${faceBatch.done}/${faceBatch.total})`
              : "收集人脸并比对"}
          </button>
          <button
            type="button"
            disabled={remark.busy}
            title="重新拉取所选节点的粉丝数与认证标记"
            className={cx("btn btn-sm")}
            onClick={() => {
              void remarkSelectedNodes();
            }}
          >
            <Icon name="refresh" size={12}></Icon>
            {" 重标选中"}
          </button>
          {selectedCount === 2 ? (
            <button
              type="button"
              title="将框选的这两个账号标记为同一人"
              className={cx("btn btn-sm")}
              onClick={() => {
                linkSelectedPair();
              }}
            >
              <Icon name="users" size={12}></Icon>
              {" 标记为同人"}
            </button>
          ) : null}
          {selectedCount === 1 ? (
            <button
              type="button"
              className={cx("btn btn-sm")}
              onClick={() => {
                inspectSingleSelected();
              }}
            >
              <Icon name="eye" size={12}></Icon>
              {" 查看详情"}
            </button>
          ) : null}
          <button
            type="button"
            title="隐藏所有框选的节点（可在底部统计条随时还原）"
            className={cx("btn btn-sm btn-danger-ghost")}
            onClick={() => {
              hideSelectedNodes();
            }}
          >
            <Icon name="eyeOff" size={12}></Icon>
            {" 不看选中"}
          </button>
          <button
            type="button"
            aria-label="取消选中"
            title="取消选中 (Esc)"
            className={cx("vg-selbar-x")}
            onClick={() => {
              clearSelection();
            }}
          >
            <Icon name="x" size={12}></Icon>
          </button>
        </div>
      ) : null}

      <GraphNodeCard scope={scope} />
    </div>
  );
}
