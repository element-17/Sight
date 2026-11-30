import { Fragment, useEffect, useId, useRef, useState } from "react";
import { classNames } from "../../classes";
import Icon from "../ui/Icon";
import styles from "../ViewGraph.module.css";
import type { GraphScope } from "./scope";
const cx = classNames(styles);

export function GraphToolbar({ scope }: { scope: GraphScope }) {
  const {
    keyword,
    loading,
    disabledPlatforms,
    platformKeywords,
    editingPlatform,
    editVal,
    graphName,
    saving,
    expandLimit,
    expandBigV,
    viewFilter,
    layoutMode,
    frozen,
    bulk,
    bulkMsg,
    faceBatch,
    remark,
    remarkMsg,
    hasRunningTask,
    forceParams,
    chipPlatforms,
    presentPlatforms,
    nodeCount,
    doSearch,
    commitKeyword,
    cancelEditKeyword,
    togglePlatform,
    startEditKeyword,
    setExpandLimit,
    setExpandBigV,
    toggleFreeze,
    relayout,
    exportPng,
    persistGraph,
    setLayoutMode,
    bulkExpand,
    bulkScanFaces,
    abortCurrentTasks,
    abortSearch,
    remarkNodes,
    setKeyword,
    setGraphName,
    setEditVal,
    setViewFilter,
    setRepulsion,
    setGravity,
    setEdgeLength,
    state,
  } = scope;

  const [paramsOpen, setParamsOpen] = useState(false);
  const paramsWrapRef = useRef<HTMLDivElement>(null);
  const canvasBarRef = useRef<HTMLDivElement>(null);
  const paramsPanelId = useId();
  const bigVSwitchId = useId();

  // 不支持原生 <input type="checkbox" switch> 时按需加载官方 polyfill
  useEffect(() => {
    if (
      typeof window !== "undefined" &&
      typeof HTMLInputElement !== "undefined" &&
      typeof window.matchMedia === "function" &&
      !("switch" in HTMLInputElement.prototype)
    ) {
      void import("input-switch-polyfill/input-switch-polyfill.css").catch(
        () => {},
      );
      void import("input-switch-polyfill").catch(() => {});
    }
  }, []);

  useEffect(() => {
    if (editingPlatform)
      document
        .querySelector<HTMLInputElement>(`[data-pid="${editingPlatform}"]`)
        ?.focus();
  }, [editingPlatform]);

  // 点击外部或按 Esc 关闭参数浮层
  useEffect(() => {
    if (!paramsOpen) return;
    const onPointerDown = (event: MouseEvent) => {
      if (
        paramsWrapRef.current &&
        !paramsWrapRef.current.contains(event.target as Node)
      ) {
        setParamsOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        setParamsOpen(false);
      }
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [paramsOpen]);

  // 无原生 focusgroup 支持时的工具栏键盘方向键漫游兜底
  useEffect(() => {
    const bar = canvasBarRef.current;
    if (!bar || "focusGroup" in HTMLElement.prototype) return;

    const getItems = () =>
      Array.from(
        bar.querySelectorAll<HTMLButtonElement>(
          'button:not([disabled]):not([data-in-popover="true"])',
        ),
      );

    const syncTabStops = (active?: HTMLElement | null) => {
      const items = getItems();
      if (!items.length) return;
      const target =
        active && items.includes(active as HTMLButtonElement)
          ? active
          : items.find((b) => b.tabIndex === 0) || items[0];
      items.forEach((b) => {
        b.tabIndex = b === target ? 0 : -1;
      });
    };

    syncTabStops();

    const onFocusIn = (event: FocusEvent) => {
      const target = event.target as HTMLElement | null;
      if (target && !target.closest("[data-params-popover]")) {
        syncTabStops(target);
      }
    };

    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      if (!target || target.closest("[data-params-popover]")) return;
      const items = getItems();
      const idx = items.indexOf(target as HTMLButtonElement);
      if (idx === -1) return;
      const rtl = getComputedStyle(bar).direction === "rtl";
      let nextIdx = -1;
      if (event.key === "ArrowRight")
        nextIdx = (idx + (rtl ? -1 : 1) + items.length) % items.length;
      else if (event.key === "ArrowLeft")
        nextIdx = (idx + (rtl ? 1 : -1) + items.length) % items.length;
      else if (event.key === "Home") nextIdx = 0;
      else if (event.key === "End") nextIdx = items.length - 1;
      if (nextIdx !== -1) {
        event.preventDefault();
        syncTabStops(items[nextIdx]);
        items[nextIdx].focus();
      }
    };

    bar.addEventListener("focusin", onFocusIn);
    bar.addEventListener("keydown", onKeyDown);
    return () => {
      bar.removeEventListener("focusin", onFocusIn);
      bar.removeEventListener("keydown", onKeyDown);
    };
  }, [presentPlatforms.length, nodeCount, hasRunningTask, layoutMode, frozen]);

  const forceDisabled = layoutMode === "layer" || frozen;

  return (
    <div className={cx("vg-deck card")}>
      {/* 第一行：主搜索栏 + 图谱名 + 持久化/导出 */}
      <div className={cx("vg-row-search")}>
        <div className={cx("vg-field vg-search-field")}>
          <Icon name="search" size={14} className={cx("vg-icon")}></Icon>
          <input
            value={keyword}
            placeholder="输入关键词，跨平台搜索用户生成关系图"
            className={cx("vg-input")}
            onChange={(event) => {
              setKeyword(event.currentTarget.value);
            }}
            onKeyDown={(event) => {
              if (event.key !== "Enter") return;
              doSearch();
            }}
          ></input>
          <button
            type="button"
            disabled={loading || !keyword.trim()}
            className={cx("btn btn-sm btn-primary vg-search-cta")}
            onClick={() => {
              doSearch();
            }}
          >
            {loading ? "搜索中" : "生成关系图"}
          </button>
          {loading ? (
            <button
              type="button"
              title="中断正在进行的跨平台搜索"
              className={cx("btn btn-sm vg-btn-abort vg-search-abort")}
              onClick={() => {
                abortSearch();
              }}
            >
              <Icon name="square" size={10}></Icon>
              {" 中断搜索"}
            </button>
          ) : null}
        </div>

        <div className={cx("vg-field vg-name-field")}>
          <Icon name="share2" size={13} className={cx("vg-icon")}></Icon>
          <input
            value={graphName}
            placeholder="图谱名称，留空则用关键词"
            title="生成成功后按此名称保存到侧边栏；同名图谱会被覆盖更新"
            className={cx("vg-input")}
            onChange={(event) => {
              setGraphName(event.currentTarget.value);
            }}
            onKeyDown={(event) => {
              if (event.key !== "Enter") return;
              doSearch();
            }}
          ></input>
        </div>

        <div className={cx("vg-file-actions")}>
          <button
            type="button"
            disabled={!nodeCount || saving}
            title="把当前图（含已展开的社交关系）保存到侧边栏；同名图谱直接覆盖更新"
            className={cx("btn btn-sm")}
            onClick={() => {
              persistGraph();
            }}
          >
            {saving ? (
              <span className={cx("spinner spinner-sm")}></span>
            ) : (
              <Icon name="check" size={13}></Icon>
            )}
            {state.activeGraphId ? "更新图谱" : "保存图谱"}
          </button>
          <button
            type="button"
            disabled={!nodeCount}
            className={cx("btn btn-sm")}
            onClick={() => {
              exportPng();
            }}
          >
            <Icon name="download" size={13}></Icon>
            {" 导出图片 "}
          </button>
        </div>
      </div>

      {/* 平台范围条 */}
      <div className={cx("vg-row-platforms")}>
        <span className={cx("vg-group-label")}>{"搜索平台"}</span>
        <div className={cx("vg-chips")}>
          {chipPlatforms.map((p) => {
            const isOff = disabledPlatforms.includes(p.id);
            return (
              <span
                key={p.id}
                title={
                  p.noCookie
                    ? p.name +
                      "：未配置 Cookie，搜索大概率失败（点击停用/启用该平台；铅笔可设专属搜索词）"
                    : isOff
                      ? "点击启用该平台（铅笔可设专属搜索词）"
                      : "点击停用该平台（铅笔可设专属搜索词）"
                }
                className={cx("vg-chip", {
                  off: isOff,
                  "no-cookie": p.noCookie && !isOff,
                })}
              >
                {editingPlatform === p.id ? (
                  <Fragment>
                    <span
                      style={{ background: p.color }}
                      className={cx("vg-chip-dot")}
                    ></span>
                    <input
                      value={editVal}
                      data-pid={p.id}
                      placeholder="搜索词，留空用主关键词"
                      className={cx("vg-chip-kw")}
                      onChange={(event) => {
                        setEditVal(event.currentTarget.value);
                      }}
                      onKeyDown={(event) => {
                        if (event.key === "Enter") {
                          event.preventDefault();
                          commitKeyword(p.id);
                        } else if (event.key === "Escape") {
                          event.preventDefault();
                          cancelEditKeyword();
                        }
                      }}
                      onBlur={() => {
                        commitKeyword(p.id);
                      }}
                    ></input>
                  </Fragment>
                ) : (
                  <Fragment>
                    <span
                      className={cx("vg-chip-click")}
                      onClick={() => {
                        togglePlatform(p.id);
                      }}
                    >
                      <span
                        style={{
                          background: p.noCookie ? "transparent" : p.color,
                        }}
                        className={cx("vg-chip-dot", { hollow: p.noCookie })}
                      ></span>
                      {p.name}
                    </span>
                    {platformKeywords[p.id] ? (
                      <span
                        title={p.name + " 专属搜索词：" + platformKeywords[p.id]}
                        className={cx("vg-chip-ov")}
                      >
                        {platformKeywords[p.id]}
                      </span>
                    ) : null}
                    <button
                      type="button"
                      title={"设置 " + p.name + " 专属搜索词（该平台搜别的词）"}
                      aria-label={"设置 " + p.name + " 专属搜索词"}
                      className={cx("vg-chip-edit")}
                      onClick={() => {
                        startEditKeyword(p.id);
                      }}
                    >
                      <Icon name="edit" size={10}></Icon>
                    </button>
                  </Fragment>
                )}
              </span>
            );
          })}
        </div>
      </div>

      {/* 第二行：画布视图筛选 + 布局控制 + 参数浮层 + 批量操作 */}
      <div
        ref={canvasBarRef}
        role="toolbar"
        aria-label="图谱画布控制"
        {...({ focusgroup: "toolbar wrap" } as Record<string, string>)}
        className={cx("vg-row-canvas")}
      >
        <div role="group" aria-label="视图筛选" className={cx("vg-group")}>
          <span className={cx("vg-group-label")}>{"视图"}</span>
          <button
            type="button"
            aria-pressed={viewFilter === "all"}
            className={cx("vg-chip vg-filter-chip", { on: viewFilter === "all" })}
            onClick={() => {
              setViewFilter("all");
            }}
          >
            {"全部"}
          </button>
          {presentPlatforms.map((p) => (
            <button
              key={p.id}
              type="button"
              aria-pressed={viewFilter === p.id}
              title={"只看" + p.name + "的子图"}
              className={cx("vg-chip vg-filter-chip", {
                on: viewFilter === p.id,
              })}
              onClick={() => {
                setViewFilter(viewFilter === p.id ? "all" : p.id);
              }}
            >
              <span
                style={{ background: p.color }}
                className={cx("vg-chip-dot")}
              ></span>
              {p.name}
            </button>
          ))}
        </div>

        <span
          role="separator"
          aria-orientation="vertical"
          className={cx("vg-sep")}
        ></span>

        <div role="group" aria-label="布局与画布" className={cx("vg-group")}>
          <span className={cx("vg-group-label")}>{"布局"}</span>
          <div className={cx("vg-seg")}>
            <button
              type="button"
              aria-pressed={layoutMode === "force"}
              className={cx({ on: layoutMode === "force" })}
              onClick={() => {
                setLayoutMode("force");
              }}
            >
              {"力导向"}
            </button>
            <button
              type="button"
              aria-pressed={layoutMode === "layer"}
              title="按平台分区排布，关键词居中"
              className={cx({ on: layoutMode === "layer" })}
              onClick={() => {
                setLayoutMode("layer");
              }}
            >
              {"分层"}
            </button>
          </div>
          <button
            type="button"
            disabled={!nodeCount || layoutMode === "layer"}
            title={
              frozen
                ? "解除停放：节点从当前位置继续自动收敛（也可切回分层布局）"
                : "停放：冻结当前布局，之后节点不再自动运动，可拖拽手动摆放"
            }
            className={cx("btn btn-sm", { "btn-primary": frozen })}
            onClick={() => {
              toggleFreeze();
            }}
          >
            <Icon name={frozen ? "play" : "pause"} size={12}></Icon>{" "}
            {frozen ? "恢复" : "停放"}
          </button>
          <button
            type="button"
            disabled={!nodeCount}
            title="重新随机布局并收敛"
            className={cx("btn btn-sm")}
            onClick={() => {
              relayout();
            }}
          >
            <Icon name="refresh" size={12}></Icon>
            {" 重排 "}
          </button>

          <div ref={paramsWrapRef} className={cx("vg-params-wrap")}>
            <button
              type="button"
              aria-expanded={paramsOpen}
              aria-controls={paramsPanelId}
              title="调节力导向斥力、引力、边长与每次展开上限"
              className={cx("btn btn-sm", { "vg-params-btn-on": paramsOpen })}
              onClick={() => {
                setParamsOpen((v) => !v);
              }}
            >
              <Icon name="sliders" size={12}></Icon>
              {" 参数 "}
            </button>

            {paramsOpen ? (
              <div
                id={paramsPanelId}
                data-params-popover="true"
                className={cx("vg-params-panel card")}
              >
                <div className={cx("vg-params-head")}>
                  <span>{"物理与展开参数"}</span>
                  {forceDisabled ? (
                    <span className={cx("vg-params-badge")}>
                      {layoutMode === "layer" ? "分层模式" : "已停放"}
                    </span>
                  ) : null}
                </div>
                <label className={cx("vg-ctl", { dim: forceDisabled })}>
                  <span className={cx("vg-ctl-head")}>
                    <span>{"斥力"}</span>
                    <b>{forceParams.repulsion}</b>
                  </span>
                  <input
                    value={forceParams.repulsion}
                    type="range"
                    min="50"
                    max="800"
                    step="10"
                    disabled={forceDisabled}
                    onChange={(event) => {
                      setRepulsion(Number(event.currentTarget.value));
                    }}
                  ></input>
                </label>
                <label className={cx("vg-ctl", { dim: forceDisabled })}>
                  <span className={cx("vg-ctl-head")}>
                    <span>{"引力"}</span>
                    <b>{forceParams.gravity.toFixed(2)}</b>
                  </span>
                  <input
                    value={forceParams.gravity}
                    type="range"
                    min="0"
                    max="0.5"
                    step="0.01"
                    disabled={forceDisabled}
                    onChange={(event) => {
                      setGravity(Number(event.currentTarget.value));
                    }}
                  ></input>
                </label>
                <label className={cx("vg-ctl", { dim: forceDisabled })}>
                  <span className={cx("vg-ctl-head")}>
                    <span>{"边长"}</span>
                    <b>{forceParams.edgeLength}</b>
                  </span>
                  <input
                    value={forceParams.edgeLength}
                    type="range"
                    min="30"
                    max="300"
                    step="10"
                    disabled={forceDisabled}
                    onChange={(event) => {
                      setEdgeLength(Number(event.currentTarget.value));
                    }}
                  ></input>
                </label>
                <div className={cx("vg-params-divider")}></div>
                <label
                  title="单次展开一个用户时，关注/粉丝各最多拉取多少人（10~500）；达上限且对方还有更多人时，可再次展开"
                  className={cx("vg-ctl vg-ctl-num")}
                >
                  <span className={cx("vg-ctl-head")}>
                    <span>{"每次展开上限"}</span>
                    <b>{expandLimit} 人/向</b>
                  </span>
                  <input
                    type="number"
                    value={expandLimit}
                    min="10"
                    max="500"
                    step="10"
                    onChange={(event) => {
                      setExpandLimit(event.currentTarget.value);
                    }}
                    onKeyDown={(event) => {
                      if (event.key !== "Enter") return;
                      setExpandLimit(event.currentTarget.value);
                      event.currentTarget.blur();
                    }}
                  ></input>
                </label>
              </div>
            ) : null}
          </div>
        </div>

        <span
          role="separator"
          aria-orientation="vertical"
          className={cx("vg-sep")}
        ></span>

        <div
          role="group"
          aria-label="批量操作"
          className={cx("vg-group vg-group-end")}
        >
          {bulkMsg ? (
            <span className={cx("vg-bulk-msg")}>{bulkMsg}</span>
          ) : null}
          {remarkMsg && !remark.busy ? (
            <span className={cx("vg-bulk-msg")}>{remarkMsg}</span>
          ) : null}
          <button
            type="button"
            disabled={!nodeCount || faceBatch.busy}
            title="自动收集当前图谱非大V节点的头像与作品图片，本地 ONNX 提取人脸特征并批量比对建边"
            className={cx("btn btn-sm vg-btn-face")}
            onClick={() => {
              void bulkScanFaces();
            }}
          >
            {faceBatch.busy ? (
              <span className={cx("spinner spinner-sm")}></span>
            ) : (
              <Icon name="scan" size={12}></Icon>
            )}
            {faceBatch.busy
              ? `提脸比对中 (${faceBatch.done}/${faceBatch.total})`
              : "自动收集人脸并比对"}
          </button>
          <button
            type="button"
            disabled={!nodeCount || remark.busy}
            title="重新拉取图内每个节点的粉丝数/认证标记，修正旧图的大V判定（旧图灰化不准时使用）"
            className={cx("btn btn-sm")}
            onClick={() => {
              remarkNodes();
            }}
          >
            {remark.busy ? (
              <span className={cx("spinner spinner-sm")}></span>
            ) : null}
            {remark.busy ? "重新标记中…" : "重新标记"}
          </button>
          <label
            htmlFor={bigVSwitchId}
            title={
              expandBigV
                ? "已开启：一键展开与框选展开都会包含粉丝≥1000或认证大V节点"
                : "已关闭：一键展开与框选展开自动跳过粉丝≥1000或认证大V节点（点击开启）"
            }
            className={cx("vg-switch-chip", { on: expandBigV })}
          >
            <span>{"展开大V"}</span>
            <input
              id={bigVSwitchId}
              type="checkbox"
              checked={expandBigV}
              {...({ switch: "" } as Record<string, string>)}
              className={cx("vg-switch-input")}
              onChange={(event) => {
                setExpandBigV(event.currentTarget.checked);
              }}
            ></input>
          </label>
          <button
            type="button"
            disabled={!nodeCount}
            title={
              (viewFilter === "all"
                ? "对当前图用户节点展开关注+粉丝（每人每方向限 20 人）；执行中再点可追加其他节点/平台"
                : "对当前筛选视图下的用户节点展开关注+粉丝（每人每方向限 20 人）") +
              (expandBigV ? " · 当前包含大V节点" : " · 当前跳过大V节点")
            }
            className={cx("btn btn-sm", { "btn-primary": !bulk.busy })}
            onClick={() => {
              bulkExpand();
            }}
          >
            {bulk.busy ? (
              <span className={cx("spinner spinner-sm")}></span>
            ) : (
              <Icon name="sparkles" size={12}></Icon>
            )}
            {bulk.busy
              ? `展开中 (${bulk.done}/${bulk.total})，点击追加`
              : "一键展开"}
          </button>
          {hasRunningTask ? (
            <button
              type="button"
              title="中断当前所有进行中的搜索、展开、人脸采集比对或重标任务"
              className={cx("btn btn-sm vg-btn-abort")}
              onClick={() => {
                abortCurrentTasks();
              }}
            >
              <Icon name="square" size={11}></Icon>
              {" 中断任务 "}
            </button>
          ) : null}
        </div>
      </div>
    </div>
  );
}
