import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
} from "react";
import { useShallow } from "zustand/react/shallow";
import { api, errorMessage } from "../api";
import { PLATFORM_MAP } from "../platforms";
import {
  openLlmModal,
  refreshIntelSummary,
  setActiveIntelEntityId,
  setUid,
  setView,
  useAppStore,
} from "../store";
import type {
  IntelCollision,
  IntelCommunitiesResponse,
  IntelCompareResponse,
  IntelEntityDetail,
  IntelEntitySummary,
  IntelOverviewResponse,
  IntelSearchResponse,
  PlatformId,
} from "../types";
import CollisionsTab from "./intel/CollisionsTab";
import CompareTab from "./intel/CompareTab";
import { cx, TAB_ORDER, type IntelTab } from "./intel/constants";
import CreateEntityDialog, {
  type CreateEntityPayload,
} from "./intel/CreateEntityDialog";
import DossierTab from "./intel/DossierTab";
import SearchTab from "./intel/SearchTab";
import Icon from "./ui/Icon";

export default function ViewIntel() {
  const idPrefix = useId();
  const { activeIntelEntityId, panelUids } = useAppStore(
    useShallow((s) => ({
      activeIntelEntityId: s.activeIntelEntityId,
      panelUids: s.uids,
    })),
  );

  const [tab, setTab] = useState<IntelTab>("dossiers");
  const tabRefs = useRef<Record<IntelTab, HTMLButtonElement | null>>({
    dossiers: null,
    collisions: null,
    compare: null,
    search: null,
  });
  const createDialogRef = useRef<HTMLDialogElement | null>(null);

  const [overview, setOverview] = useState<IntelOverviewResponse | null>(null);
  const [entities, setEntities] = useState<IntelEntitySummary[]>([]);
  const [selectedId, setSelectedId] = useState<string>(
    activeIntelEntityId || "",
  );
  const [detail, setDetail] = useState<IntelEntityDetail | null>(null);
  const [loadingList, setLoadingList] = useState(false);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [notice, setNotice] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  const [rebuilding, setRebuilding] = useState(false);
  const [scanningAll, setScanningAll] = useState(false);
  const [creating, setCreating] = useState(false);
  const [evolving, setEvolving] = useState(false);
  const [collidingOne, setCollidingOne] = useState(false);

  const [collisions, setCollisions] = useState<IntelCollision[]>([]);
  const [collisionStatusFilter, setCollisionStatusFilter] = useState("new");
  const [collisionTypeFilter, setCollisionTypeFilter] = useState("all");
  const [loadingCollisions, setLoadingCollisions] = useState(false);

  const [compareIds, setCompareIds] = useState<string[]>([]);
  const [compareResult, setCompareResult] = useState<IntelCompareResponse | null>(null);
  const [comparing, setComparing] = useState(false);
  const [communities, setCommunities] = useState<IntelCommunitiesResponse | null>(null);
  const [loadingCommunities, setLoadingCommunities] = useState(false);

  const [searchQuery, setSearchQuery] = useState("");
  const [searchSourceType, setSearchSourceType] = useState("");
  const [searchResult, setSearchResult] = useState<IntelSearchResponse | null>(null);
  const [searching, setSearching] = useState(false);

  const loadOverviewAndEntities = useCallback(async () => {
    setLoadingList(true);
    try {
      const [ov, list] = await Promise.all([
        api.get<IntelOverviewResponse>("/intel/overview"),
        api.get<IntelEntitySummary[]>("/intel/entities"),
      ]);
      setOverview(ov);
      setEntities(list || []);
      void refreshIntelSummary();
      setSelectedId((prev) => {
        if (prev && list.some((e) => e.id === prev)) return prev;
        if (activeIntelEntityId && list.some((e) => e.id === activeIntelEntityId)) {
          return activeIntelEntityId;
        }
        return list[0]?.id || "";
      });
    } catch (e) {
      setNotice({ kind: "err", text: `加载情报库失败：${errorMessage(e)}` });
    } finally {
      setLoadingList(false);
    }
  }, [activeIntelEntityId]);

  const loadEntityDetail = useCallback(async (entityId: string) => {
    if (!entityId) {
      setDetail(null);
      return;
    }
    setLoadingDetail(true);
    try {
      setDetail(await api.get<IntelEntityDetail>(`/intel/entities/${entityId}`));
    } catch (e) {
      setNotice({ kind: "err", text: `读取档案详情失败：${errorMessage(e)}` });
    } finally {
      setLoadingDetail(false);
    }
  }, []);

  const loadCollisions = useCallback(async () => {
    setLoadingCollisions(true);
    try {
      const rows = await api.get<IntelCollision[]>("/intel/collisions", {
        status: collisionStatusFilter,
        collision_type: collisionTypeFilter,
        limit: 120,
      });
      setCollisions(rows || []);
    } catch (e) {
      setNotice({ kind: "err", text: `读取碰撞列表失败：${errorMessage(e)}` });
    } finally {
      setLoadingCollisions(false);
    }
  }, [collisionStatusFilter, collisionTypeFilter]);

  const loadCommunities = useCallback(async () => {
    setLoadingCommunities(true);
    try {
      setCommunities(await api.get<IntelCommunitiesResponse>("/intel/communities"));
    } catch (e) {
      setNotice({ kind: "err", text: `社区发现计算失败：${errorMessage(e)}` });
    } finally {
      setLoadingCommunities(false);
    }
  }, []);

  useEffect(() => {
    void loadOverviewAndEntities();
  }, [loadOverviewAndEntities]);

  useEffect(() => {
    if (activeIntelEntityId && activeIntelEntityId !== selectedId) {
      setSelectedId(activeIntelEntityId);
      setTab("dossiers");
    }
  }, [activeIntelEntityId, selectedId]);

  useEffect(() => {
    if (selectedId) {
      setActiveIntelEntityId(selectedId);
      void loadEntityDetail(selectedId);
    } else {
      setDetail(null);
    }
  }, [selectedId, loadEntityDetail]);

  useEffect(() => {
    if (tab === "collisions") void loadCollisions();
    if (tab === "compare" && !communities) void loadCommunities();
  }, [tab, loadCollisions, loadCommunities, communities]);

  function selectTab(next: IntelTab) {
    setTab(next);
    const btn = tabRefs.current[next];
    if (btn && typeof btn.scrollIntoView === "function") {
      btn.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }

  function handleTabKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    const idx = TAB_ORDER.indexOf(tab);
    let nextIdx = -1;
    if (e.key === "ArrowRight") nextIdx = (idx + 1) % TAB_ORDER.length;
    else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + TAB_ORDER.length) % TAB_ORDER.length;
    else if (e.key === "Home") nextIdx = 0;
    else if (e.key === "End") nextIdx = TAB_ORDER.length - 1;
    if (nextIdx >= 0) {
      e.preventDefault();
      const next = TAB_ORDER[nextIdx];
      selectTab(next);
      tabRefs.current[next]?.focus();
    }
  }

  async function handleRebuildIndex(withEmbed: boolean) {
    setRebuilding(true);
    setNotice(null);
    try {
      const res = await api.post<{
        upserted: number;
        changed: number;
        embedded: number;
        embedding_error?: string;
        collisions?: { new_collisions: number };
      }>("/intel/index/rebuild", { embed: withEmbed, run_collisions: true });
      const embText = withEmbed
        ? `，向量化 ${res.embedded || 0} 条${res.embedding_error ? `（向量警告：${res.embedding_error}）` : ""}`
        : "";
      setNotice({
        kind: "ok",
        text: `索引同步完成：处理 ${res.upserted} 个分块（变更 ${res.changed} 条）${embText}，待核查碰撞 ${res.collisions?.new_collisions ?? 0} 条。`,
      });
      await loadOverviewAndEntities();
      if (selectedId) await loadEntityDetail(selectedId);
      if (tab === "collisions") await loadCollisions();
    } catch (e) {
      setNotice({ kind: "err", text: `重建索引失败：${errorMessage(e)}` });
    } finally {
      setRebuilding(false);
    }
  }

  async function handleScanAllCollisions() {
    setScanningAll(true);
    setNotice(null);
    try {
      const res = await api.post<{
        scanned_entities: number;
        detections_processed: number;
        new_collisions: number;
      }>("/intel/collisions/scan", {});
      setNotice({
        kind: "ok",
        text: `全库撞库扫描完成：覆盖 ${res.scanned_entities} 个实体档案，发现/更新 ${res.detections_processed} 条关联信号，待核查 ${res.new_collisions} 条。`,
      });
      await loadOverviewAndEntities();
      if (selectedId) await loadEntityDetail(selectedId);
      await loadCollisions();
    } catch (e) {
      setNotice({ kind: "err", text: `碰撞扫描失败：${errorMessage(e)}` });
    } finally {
      setScanningAll(false);
    }
  }

  async function handleCreateEntity(payload: CreateEntityPayload) {
    setCreating(true);
    try {
      const created = await api.post<IntelEntityDetail>("/intel/entities", {
        ...payload,
        run_collisions: true,
      });
      createDialogRef.current?.close();
      setNotice({ kind: "ok", text: `已建立实体档案「${created.name}」并完成自动入库索引与撞库扫描。` });
      await loadOverviewAndEntities();
      setSelectedId(created.id);
      setDetail(created);
    } catch (err) {
      setNotice({ kind: "err", text: `新建实体失败：${errorMessage(err)}` });
    } finally {
      setCreating(false);
    }
  }

  async function handleCollisionAction(
    col: IntelCollision,
    status: "confirmed" | "dismissed" | "new",
    mergeAccount = false,
  ) {
    try {
      const res = await api.patch<{
        collision: IntelCollision;
        merged_entity?: IntelEntityDetail | null;
      }>(`/intel/collisions/${col.id}`, { status, merge_account: mergeAccount });
      if (mergeAccount && res.merged_entity) {
        setNotice({ kind: "ok", text: `已确认碰撞并将疑似账号直接合并至实体档案「${res.merged_entity.name}」。` });
      }
      if (detail) await loadEntityDetail(detail.id);
      if (tab === "collisions") await loadCollisions();
      await loadOverviewAndEntities();
    } catch (e) {
      setNotice({ kind: "err", text: `处置碰撞失败：${errorMessage(e)}` });
    }
  }

  async function runCompare(ids = compareIds) {
    if (ids.length < 2) {
      setNotice({ kind: "err", text: "请至少选择 2 个实体档案进行对比。" });
      return;
    }
    setComparing(true);
    setNotice(null);
    try {
      setCompareResult(await api.post<IntelCompareResponse>("/intel/compare", { entity_ids: ids }));
    } catch (e) {
      setNotice({ kind: "err", text: `对比矩阵计算失败：${errorMessage(e)}` });
    } finally {
      setComparing(false);
    }
  }

  function jumpToCompare(ids: string[]) {
    const clean = Array.from(new Set(ids.filter(Boolean))).slice(0, 6);
    setCompareIds(clean);
    selectTab("compare");
    if (clean.length >= 2) void runCompare(clean);
  }

  async function handleHybridSearch(e?: FormEvent) {
    e?.preventDefault();
    const q = searchQuery.trim();
    if (!q) return;
    setSearching(true);
    setNotice(null);
    try {
      setSearchResult(
        await api.get<IntelSearchResponse>("/intel/search", {
          q,
          source_types: searchSourceType || undefined,
          limit: 30,
        }),
      );
    } catch (err) {
      setNotice({ kind: "err", text: `混合检索失败：${errorMessage(err)}` });
    } finally {
      setSearching(false);
    }
  }

  function jumpToPlatformAccount(platform: string, uid: string) {
    if (PLATFORM_MAP[platform]) {
      setUid(platform as PlatformId, uid);
      setView(platform as PlatformId);
    }
  }

  const stats = overview?.stats;
  const retrieval = overview?.retrieval;

  return (
    <div className={cx("intel-root")}>
      <section className={`card ${cx("header-card")}`}>
        <div className={cx("header-top")}>
          <div className={cx("header-title-wrap")}>
            <h2 className={cx("header-title")}>
              <Icon name="database" size={17} />
              长期多目标情报库 · Write-time Hybrid RAG
            </h2>
            <div className={cx("header-sub")}>
              一等公民实体活档案 · Graphiti 双时态演化 · OpenAleph 四维自动撞库 · 真实图谱社区发现
              {retrieval ? (
                <>
                  {" · 检索引擎："}
                  <strong>
                    {retrieval.embedding_configured
                      ? `FTS5 + ${retrieval.vector_backend} (${retrieval.embedding_model})`
                      : `离线 FTS5 + IDF（${retrieval.sqlite_vec_available ? "sqlite-vec 就绪" : retrieval.vector_backend}）`}
                  </strong>
                </>
              ) : null}
            </div>
          </div>
          <div className={cx("header-actions")}>
            <button type="button" className="btn btn-sm" onClick={openLlmModal}>
              <Icon name="sliders" size={13} />
              向量配置
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={rebuilding}
              onClick={() => void handleRebuildIndex(Boolean(retrieval?.embedding_configured))}
            >
              {rebuilding ? <span className="spinner spinner-sm" /> : <Icon name="refresh" size={13} />}
              同步全库索引
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={scanningAll}
              onClick={() => void handleScanAllCollisions()}
            >
              {scanningAll ? <span className="spinner spinner-sm" /> : <Icon name="zap" size={13} />}
              全库碰撞扫描
            </button>
            <button
              type="button"
              className="btn btn-sm btn-primary"
              onClick={() => createDialogRef.current?.showModal()}
            >
              <Icon name="plus" size={13} />
              新建实体档案
            </button>
          </div>
        </div>

        <div className={cx("metrics-grid")}>
          <div className={cx("metric-tile")}>
            <span className={cx("metric-label")}>实体档案 / 重点关注</span>
            <span className={cx("metric-value")}>
              {stats?.entity_count ?? 0}
              <span className={cx("metric-sub")}>
                重点 {stats?.watchlist_count ?? 0} · 账号 {stats?.bound_accounts ?? 0}
              </span>
            </span>
          </div>
          <div className={cx("metric-tile")}>
            <span className={cx("metric-label")}>待核查跨目标碰撞</span>
            <span className={cx("metric-value", { "metric-value-warn": (stats?.new_collisions ?? 0) > 0 })}>
              {stats?.new_collisions ?? 0}
              <span className={cx("metric-sub")}>已确认 {stats?.confirmed_collisions ?? 0}</span>
            </span>
          </div>
          <div className={cx("metric-tile")}>
            <span className={cx("metric-label")}>双时态事实 / 演化版本</span>
            <span className={cx("metric-value", "metric-value-accent")}>
              {stats?.active_claims ?? 0}
              <span className={cx("metric-sub")}>
                历史演进 {stats?.historical_claims ?? 0} · 版本 {stats?.revision_count ?? 0}
              </span>
            </span>
          </div>
          <div className={cx("metric-tile")}>
            <span className={cx("metric-label")}>混合检索分块 / 向量</span>
            <span className={cx("metric-value")}>
              {stats?.chunk_count ?? 0}
              <span className={cx("metric-sub")}>
                稠密向量 {stats?.embedding_count ?? 0} · 人脸 {stats?.face_embedding_count ?? 0}
              </span>
            </span>
          </div>
        </div>

        {notice ? (
          <div
            role="status"
            aria-live="polite"
            className={cx("notice-bar", notice.kind === "ok" ? "notice-ok" : "notice-err")}
          >
            <span>{notice.text}</span>
            <button type="button" className="btn btn-sm" onClick={() => setNotice(null)}>
              关闭
            </button>
          </div>
        ) : null}

        <div
          role="tablist"
          aria-label="情报库功能视图"
          className={cx("tabs-bar")}
          onKeyDown={handleTabKeyDown}
        >
          {(
            [
              ["dossiers", "user", "实体活档案"],
              ["collisions", "zap", "线索碰撞台"],
              ["compare", "layers", "多目标对比 & 圈层"],
              ["search", "search", "全库混合检索"],
            ] as const
          ).map(([key, icon, label]) => (
            <button
              key={key}
              ref={(el) => {
                tabRefs.current[key] = el;
              }}
              type="button"
              role="tab"
              id={`${idPrefix}-tab-${key}`}
              aria-selected={tab === key}
              tabIndex={tab === key ? 0 : -1}
              className={cx("tab-btn")}
              onClick={() => selectTab(key)}
            >
              <Icon name={icon} size={14} />
              {label}
              {key === "collisions" && (stats?.new_collisions ?? 0) > 0 ? (
                <span className={cx("tab-badge")}>{stats?.new_collisions}</span>
              ) : null}
            </button>
          ))}
        </div>
      </section>

      <div role="tabpanel" aria-labelledby={`${idPrefix}-tab-dossiers`} hidden={tab !== "dossiers"}>
        <div className={cx("tab-panel-inner")}>
          <DossierTab
            entities={entities}
            selectedId={selectedId}
            detail={detail}
            loadingList={loadingList}
            loadingDetail={loadingDetail}
            evolving={evolving}
            collidingOne={collidingOne}
            onSelectEntity={setSelectedId}
            onToggleWatchlist={(ent) => {
              void api
                .patch<IntelEntityDetail>(`/intel/entities/${ent.id}`, { watchlist: !ent.watchlist })
                .then((updated) => {
                  if (detail?.id === ent.id) setDetail(updated);
                  return loadOverviewAndEntities();
                })
                .catch((e) => setNotice({ kind: "err", text: errorMessage(e) }));
            }}
            onDeleteEntity={(ent) => {
              if (!window.confirm(`确定删除实体档案「${ent.name}」吗？（不会删除原始快照和 AI 侧写会话）`)) return;
              void api
                .del(`/intel/entities/${ent.id}`)
                .then(() => {
                  setNotice({ kind: "ok", text: `已删除实体档案「${ent.name}」。` });
                  if (selectedId === ent.id) setSelectedId("");
                  return loadOverviewAndEntities();
                })
                .catch((e) => setNotice({ kind: "err", text: errorMessage(e) }));
            }}
            onEvolve={() => {
              if (!detail) return;
              setEvolving(true);
              setNotice(null);
              void api
                .post<{ entity: IntelEntityDetail; revision: { version: number; delta?: { summary_text?: string } }; collisions_detected: number }>(
                  `/intel/entities/${detail.id}/evolve`,
                  { run_collisions: true },
                )
                .then((res) => {
                  setDetail(res.entity);
                  setNotice({
                    kind: "ok",
                    text: `v${res.revision.version} 增量演化完成：${res.revision.delta?.summary_text || "已更新"}（碰撞信号 ${res.collisions_detected} 条）。`,
                  });
                  return loadOverviewAndEntities();
                })
                .catch((e) => setNotice({ kind: "err", text: `增量演化失败：${errorMessage(e)}` }))
                .finally(() => setEvolving(false));
            }}
            onCollideOne={() => {
              if (!detail) return;
              setCollidingOne(true);
              setNotice(null);
              void api
                .post<{ detected: number }>(`/intel/entities/${detail.id}/collide`, {})
                .then((res) => {
                  setNotice({ kind: "ok", text: `针对「${detail.name}」的四维撞库完成：命中 ${res.detected} 条关联信号。` });
                  return Promise.all([loadEntityDetail(detail.id), loadOverviewAndEntities()]);
                })
                .catch((e) => setNotice({ kind: "err", text: `碰撞检查失败：${errorMessage(e)}` }))
                .finally(() => setCollidingOne(false));
            }}
            onBindAccount={async (platform, uid, nickname) => {
              if (!detail) return;
              try {
                const updated = await api.post<IntelEntityDetail>(`/intel/entities/${detail.id}/accounts`, {
                  platform, uid, nickname, run_collisions: true,
                });
                setDetail(updated);
                setNotice({ kind: "ok", text: "已绑定跨平台账号，并自动同步 same 关系边与碰撞扫描。" });
                await loadOverviewAndEntities();
              } catch (e) {
                setNotice({ kind: "err", text: `绑定失败：${errorMessage(e)}` });
              }
            }}
            onUnbindAccount={(platform, uid) => {
              if (!detail) return;
              void api
                .del<IntelEntityDetail>(`/intel/entities/${detail.id}/accounts`, { platform, uid })
                .then((updated) => {
                  setDetail(updated);
                  return loadOverviewAndEntities();
                })
                .catch((e) => setNotice({ kind: "err", text: errorMessage(e) }));
            }}
            onAddClaim={async (dimension, statement) => {
              if (!detail) return;
              try {
                const res = await api.post<{ entity: IntelEntityDetail }>(`/intel/entities/${detail.id}/claims`, {
                  dimension, fact_key: `manual:${dimension}:${Date.now()}`, statement, confidence: "high",
                });
                setDetail(res.entity);
                await loadOverviewAndEntities();
              } catch (e) {
                setNotice({ kind: "err", text: `录入事实失败：${errorMessage(e)}` });
              }
            }}
            onUpdateClaimStatus={(claimId, status) => {
              if (!detail) return;
              void api
                .patch(`/intel/claims/${claimId}`, { status })
                .then(() => Promise.all([loadEntityDetail(detail.id), loadOverviewAndEntities()]))
                .catch((e) => setNotice({ kind: "err", text: errorMessage(e) }));
            }}
            onCollisionAction={(col, status, merge) => void handleCollisionAction(col, status, merge)}
            onCompare={jumpToCompare}
            onJumpPlatform={jumpToPlatformAccount}
          />
        </div>
      </div>

      <div role="tabpanel" aria-labelledby={`${idPrefix}-tab-collisions`} hidden={tab !== "collisions"}>
        <div className={cx("tab-panel-inner")}>
          <CollisionsTab
            collisions={collisions}
            loading={loadingCollisions}
            scanningAll={scanningAll}
            statusFilter={collisionStatusFilter}
            typeFilter={collisionTypeFilter}
            onStatusFilterChange={setCollisionStatusFilter}
            onTypeFilterChange={setCollisionTypeFilter}
            onRefresh={() => void loadCollisions()}
            onScanAll={() => void handleScanAllCollisions()}
            onAction={(col, status, merge) => void handleCollisionAction(col, status, merge)}
            onCompare={jumpToCompare}
          />
        </div>
      </div>

      <div role="tabpanel" aria-labelledby={`${idPrefix}-tab-compare`} hidden={tab !== "compare"}>
        <div className={cx("tab-panel-inner")}>
          <CompareTab
            entities={entities}
            compareIds={compareIds}
            compareResult={compareResult}
            comparing={comparing}
            communities={communities}
            loadingCommunities={loadingCommunities}
            onToggleCompareId={(id) =>
              setCompareIds((prev) =>
                prev.includes(id) ? prev.filter((x) => x !== id) : prev.length < 6 ? [...prev, id] : prev,
              )
            }
            onRunCompare={() => void runCompare()}
            onReloadCommunities={() => void loadCommunities()}
            onOpenEntity={(id) => {
              setSelectedId(id);
              selectTab("dossiers");
            }}
          />
        </div>
      </div>

      <div role="tabpanel" aria-labelledby={`${idPrefix}-tab-search`} hidden={tab !== "search"}>
        <div className={cx("tab-panel-inner")}>
          <SearchTab
            query={searchQuery}
            sourceType={searchSourceType}
            result={searchResult}
            searching={searching}
            onQueryChange={setSearchQuery}
            onSourceTypeChange={setSearchSourceType}
            onSubmit={(e) => void handleHybridSearch(e)}
            onOpenEntity={(id) => {
              setSelectedId(id);
              selectTab("dossiers");
            }}
            onJumpPlatform={jumpToPlatformAccount}
          />
        </div>
      </div>

      <CreateEntityDialog
        dialogRef={createDialogRef}
        panelUids={panelUids}
        creating={creating}
        onCreate={handleCreateEntity}
      />
    </div>
  );
}
