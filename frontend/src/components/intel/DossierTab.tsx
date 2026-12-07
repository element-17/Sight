import { useMemo, useState, type FormEvent } from "react";
import { PLATFORMS, PLATFORM_MAP } from "../../platforms";
import { openAgentSession } from "../../store";
import type {
  IntelCollision,
  IntelEntityDetail,
  IntelEntitySummary,
  PlatformId,
} from "../../types";
import Icon from "../ui/Icon";
import CollisionCard from "./CollisionCard";
import { cx, DIMENSION_LABELS, fmtTime, pct } from "./constants";

export default function DossierTab({
  entities,
  selectedId,
  detail,
  loadingList,
  loadingDetail,
  evolving,
  collidingOne,
  onSelectEntity,
  onToggleWatchlist,
  onDeleteEntity,
  onEvolve,
  onCollideOne,
  onBindAccount,
  onUnbindAccount,
  onAddClaim,
  onUpdateClaimStatus,
  onCollisionAction,
  onCompare,
  onJumpPlatform,
}: {
  entities: IntelEntitySummary[];
  selectedId: string;
  detail: IntelEntityDetail | null;
  loadingList: boolean;
  loadingDetail: boolean;
  evolving: boolean;
  collidingOne: boolean;
  onSelectEntity: (id: string) => void;
  onToggleWatchlist: (ent: IntelEntitySummary) => void;
  onDeleteEntity: (ent: IntelEntitySummary) => void;
  onEvolve: () => void;
  onCollideOne: () => void;
  onBindAccount: (platform: PlatformId, uid: string, nickname: string) => Promise<void>;
  onUnbindAccount: (platform: string, uid: string) => void;
  onAddClaim: (dimension: string, statement: string) => Promise<void>;
  onUpdateClaimStatus: (claimId: string, status: string) => void;
  onCollisionAction: (
    col: IntelCollision,
    status: "confirmed" | "dismissed" | "new",
    mergeAccount?: boolean,
  ) => void;
  onCompare: (ids: string[]) => void;
  onJumpPlatform: (platform: string, uid: string) => void;
}) {
  const [rosterQuery, setRosterQuery] = useState("");
  const [watchlistOnly, setWatchlistOnly] = useState(false);
  const [showHistoricalClaims, setShowHistoricalClaims] = useState(true);
  const [bindPlatform, setBindPlatform] = useState<PlatformId>("bilibili");
  const [bindUid, setBindUid] = useState("");
  const [bindNick, setBindNick] = useState("");
  const [newClaimDim, setNewClaimDim] = useState("general");
  const [newClaimStmt, setNewClaimStmt] = useState("");

  const filteredEntities = useMemo(() => {
    const q = rosterQuery.trim().toLowerCase();
    return entities.filter((e) => {
      if (watchlistOnly && !e.watchlist) return false;
      if (!q) return true;
      return (
        e.name.toLowerCase().includes(q) ||
        e.headline.toLowerCase().includes(q) ||
        e.tags.some((t) => t.toLowerCase().includes(q)) ||
        e.aliases.some((a) => a.toLowerCase().includes(q))
      );
    });
  }, [entities, rosterQuery, watchlistOnly]);

  const visibleClaims = useMemo(() => {
    if (!detail?.claims) return [];
    return showHistoricalClaims
      ? detail.claims
      : detail.claims.filter((c) => c.status === "active");
  }, [detail, showHistoricalClaims]);

  const activeClaimsCount = useMemo(
    () => (detail?.claims || []).filter((c) => c.status === "active").length,
    [detail],
  );
  const historyClaimsCount = (detail?.claims.length || 0) - activeClaimsCount;

  async function submitBind(e: FormEvent) {
    e.preventDefault();
    if (!bindUid.trim()) return;
    await onBindAccount(bindPlatform, bindUid.trim(), bindNick.trim());
    setBindUid("");
    setBindNick("");
  }

  async function submitClaim(e: FormEvent) {
    e.preventDefault();
    if (!newClaimStmt.trim()) return;
    await onAddClaim(newClaimDim, newClaimStmt.trim());
    setNewClaimStmt("");
  }

  return (
    <div className={cx("dossier-layout")}>
      <aside className={`card ${cx("roster-card")}`}>
        <div className={cx("roster-tools")}>
          <input
            type="search"
            className="input"
            aria-label="筛选实体档案"
            placeholder="按名称、别名或标签筛选…"
            value={rosterQuery}
            onChange={(e) => setRosterQuery(e.currentTarget.value)}
          />
          <button
            type="button"
            className={`btn btn-sm ${watchlistOnly ? "btn-primary" : ""}`}
            title="仅看重点关注实体"
            onClick={() => setWatchlistOnly((v) => !v)}
          >
            <Icon name="star" size={13} />
          </button>
        </div>
        {loadingList && entities.length === 0 ? (
          <div className={cx("empty-state")}>正在加载实体档案…</div>
        ) : filteredEntities.length === 0 ? (
          <div className={cx("empty-state")}>
            暂无匹配实体档案。点击右上角「新建实体档案」，或完成一次 AI 侧写后自动沉淀入库。
          </div>
        ) : (
          <div className={cx("roster-list")}>
            {filteredEntities.map((ent) => {
              const newC = ent.counts?.new_collisions || 0;
              return (
                <button
                  key={ent.id}
                  type="button"
                  className={cx("roster-item", {
                    "roster-item-active": ent.id === selectedId,
                  })}
                  onClick={() => onSelectEntity(ent.id)}
                >
                  <div className={cx("roster-top")}>
                    <span className={cx("roster-name")}>
                      {ent.watchlist ? (
                        <span className={cx("star-on")} title="重点关注">
                          ★
                        </span>
                      ) : null}
                      {ent.name}
                    </span>
                    {newC > 0 ? (
                      <span className={cx("pill-warn")}>{newC} 碰撞</span>
                    ) : null}
                  </div>
                  {ent.headline ? (
                    <div className={cx("roster-headline")}>{ent.headline}</div>
                  ) : null}
                  <div className={cx("roster-meta")}>
                    <span>{ent.accounts.length} 平台</span>
                    <span>·</span>
                    <span>{ent.counts?.active_claims || 0} 事实</span>
                    <span>·</span>
                    <span>v{ent.counts?.revision_count || 1}</span>
                  </div>
                </button>
              );
            })}
          </div>
        )}
      </aside>

      <div className={cx("detail-col")}>
        {loadingDetail && !detail ? (
          <div className={cx("empty-state")}>正在载入档案详情…</div>
        ) : !detail ? (
          <div className={cx("empty-state")}>
            请在左侧选择一个实体档案，或点击右上角「新建实体档案」开始长期多目标追踪。
          </div>
        ) : (
          <>
            <section className={`card ${cx("detail-card")}`}>
              <div className={cx("detail-head")}>
                <div>
                  <h3 className={cx("detail-title")}>
                    {detail.name}
                    {detail.watchlist ? (
                      <span className={cx("pill-warn")}>重点关注</span>
                    ) : null}
                  </h3>
                  {detail.headline ? (
                    <div className={cx("detail-headline")}>{detail.headline}</div>
                  ) : null}
                </div>
                <div className={cx("detail-actions")}>
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => onToggleWatchlist(detail)}
                  >
                    <Icon name="star" size={12} />
                    {detail.watchlist ? "取消重点" : "加入重点"}
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={evolving}
                    onClick={onEvolve}
                    title="基于最新本地快照与时间线执行零 LLM 增量演化核验"
                  >
                    {evolving ? (
                      <span className="spinner spinner-sm" />
                    ) : (
                      <Icon name="activity" size={12} />
                    )}
                    增量演化核验
                  </button>
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={collidingOne}
                    onClick={onCollideOne}
                  >
                    {collidingOne ? (
                      <span className="spinner spinner-sm" />
                    ) : (
                      <Icon name="zap" size={12} />
                    )}
                    四维撞库
                  </button>
                  {detail.primary_session_id ? (
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => openAgentSession(detail.primary_session_id)}
                    >
                      <Icon name="sparkles" size={12} />
                      查看侧写报告
                    </button>
                  ) : null}
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => onDeleteEntity(detail)}
                  >
                    <Icon name="trash" size={12} />
                    删除
                  </button>
                </div>
              </div>

              {detail.tags.length > 0 || detail.aliases.length > 0 ? (
                <div className={cx("chips-row")}>
                  {detail.tags.map((t) => (
                    <span key={t} className="tag">{t}</span>
                  ))}
                  {detail.aliases.map((a) => (
                    <span key={a} className="chip">别名：{a}</span>
                  ))}
                </div>
              ) : null}

              <div>
                <div className={cx("section-title")} style={{ marginBottom: 8 }}>
                  <span>
                    跨平台绑定账号（{detail.accounts.length} 个 · 自动同步图谱 same 边）
                  </span>
                </div>
                <div className={cx("chips-row")} style={{ marginBottom: 10 }}>
                  {detail.accounts.map((acc) => {
                    const p = PLATFORM_MAP[acc.platform];
                    return (
                      <span key={`${acc.platform}:${acc.uid}`} className={cx("account-chip")}>
                        <span className={cx("account-dot")} style={{ background: p?.color || "#2f62e0" }} />
                        <button
                          type="button"
                          className={cx("account-link")}
                          onClick={() => onJumpPlatform(acc.platform, acc.uid)}
                          title="跳转至平台视图查看实时资料"
                        >
                          {p?.name || acc.platform} · {acc.nickname || acc.uid}
                        </button>
                        <button
                          type="button"
                          className={cx("account-del")}
                          aria-label={`解绑 ${acc.platform} ${acc.uid}`}
                          onClick={() => onUnbindAccount(acc.platform, acc.uid)}
                        >
                          <Icon name="x" size={11} />
                        </button>
                      </span>
                    );
                  })}
                </div>
                <form className={cx("inline-form")} onSubmit={(e) => void submitBind(e)}>
                  <select
                    aria-label="选择绑定平台"
                    className="input"
                    style={{ width: 120 }}
                    value={bindPlatform}
                    onChange={(e) => setBindPlatform(e.currentTarget.value as PlatformId)}
                  >
                    {PLATFORMS.map((p) => (
                      <option key={p.id} value={p.id}>{p.name}</option>
                    ))}
                  </select>
                  <input
                    type="text"
                    className="input"
                    style={{ width: 170 }}
                    placeholder="输入账号 UID / 用户名"
                    value={bindUid}
                    onChange={(e) => setBindUid(e.currentTarget.value)}
                  />
                  <input
                    type="text"
                    className="input"
                    style={{ width: 140 }}
                    placeholder="备注昵称（可选）"
                    value={bindNick}
                    onChange={(e) => setBindNick(e.currentTarget.value)}
                  />
                  <button type="submit" className="btn btn-sm" disabled={!bindUid.trim()}>
                    <Icon name="plus" size={12} />
                    绑定账号
                  </button>
                </form>
              </div>
            </section>

            <section className={`card ${cx("detail-card")}`}>
              <h4 className={cx("section-title")}>
                <span>
                  库内关联碰撞线索（
                  {detail.collisions.filter((c) => c.status !== "dismissed").length} 条有效）
                </span>
              </h4>
              {detail.collisions.length === 0 ? (
                <div className={cx("header-sub")}>
                  暂未发现该实体与库内其他目标或未归档节点的高置信碰撞；随着归档目标增加或点击「四维撞库」将自动浮现暗线。
                </div>
              ) : (
                <div className={cx("collision-list")}>
                  {detail.collisions.map((col) => (
                    <CollisionCard
                      key={col.id}
                      collision={col}
                      onAction={onCollisionAction}
                      onCompare={onCompare}
                    />
                  ))}
                </div>
              )}
            </section>

            <section className={`card ${cx("detail-card")}`}>
              <div className={cx("section-title")}>
                <span>
                  双时态事实账本（当前有效 {activeClaimsCount} · 历史演进 {historyClaimsCount}）
                </span>
                <label style={{ fontSize: 12, fontWeight: 400, color: "var(--text-2)", display: "inline-flex", alignItems: "center", gap: 6, cursor: "pointer" }}>
                  <input
                    type="checkbox"
                    checked={showHistoricalClaims}
                    onChange={(e) => setShowHistoricalClaims(e.currentTarget.checked)}
                  />
                  显示历史失效/覆写轨迹
                </label>
              </div>

              <form className={cx("inline-form")} onSubmit={(e) => void submitClaim(e)}>
                <select
                  aria-label="事实维度"
                  className="input"
                  style={{ width: 112 }}
                  value={newClaimDim}
                  onChange={(e) => setNewClaimDim(e.currentTarget.value)}
                >
                  {Object.entries(DIMENSION_LABELS).map(([k, v]) => (
                    <option key={k} value={k}>{v}</option>
                  ))}
                </select>
                <input
                  type="text"
                  className="input"
                  style={{ flex: 1, minWidth: 200 }}
                  placeholder="手工录入一条确凿事实（自动纳入双时态账本与检索索引）…"
                  value={newClaimStmt}
                  onChange={(e) => setNewClaimStmt(e.currentTarget.value)}
                />
                <button type="submit" className="btn btn-sm" disabled={!newClaimStmt.trim()}>
                  记入账本
                </button>
              </form>

              {visibleClaims.length === 0 ? (
                <div className={cx("header-sub")}>
                  暂无结构化事实记录。点击「增量演化核验」或运行一次 AI 侧写将自动沉淀事实。
                </div>
              ) : (
                <div className={cx("claims-list")}>
                  {visibleClaims.map((c) => {
                    const isOld = c.status !== "active";
                    return (
                      <div key={c.id} className={cx("claim-row", { "claim-row-superseded": isOld })}>
                        <div className={cx("claim-head")}>
                          <div className={cx("chips-row")}>
                            <span className="chip">{DIMENSION_LABELS[c.dimension] || c.dimension}</span>
                            <span className="tag">{c.confidence}</span>
                            <span>
                              生效：{fmtTime(c.valid_at)}
                              {c.invalid_at ? ` → 失效：${fmtTime(c.invalid_at)}` : ""}
                            </span>
                          </div>
                          <div className={cx("chips-row")}>
                            {c.evidence_ids.map((eid) => (
                              <span key={eid} className="tag">[{eid}]</span>
                            ))}
                            {!isOld ? (
                              <button
                                type="button"
                                className="btn btn-sm"
                                onClick={() => onUpdateClaimStatus(c.id, "retracted")}
                              >
                                标记失效
                              </button>
                            ) : (
                              <span className="chip">{c.status}</span>
                            )}
                          </div>
                        </div>
                        <div className={cx("claim-stmt")}>{c.statement}</div>
                      </div>
                    );
                  })}
                </div>
              )}
            </section>

            <section className={`card ${cx("detail-card")}`}>
              <h4 className={cx("section-title")}>
                <span>活档案增量演化轨迹（{detail.revisions.length} 个版本）</span>
              </h4>
              {detail.revisions.length === 0 ? (
                <div className={cx("header-sub")}>
                  暂无版本演化记录，点击上方「增量演化核验」即可记录当前版本基线。
                </div>
              ) : (
                <div className={cx("rev-list")}>
                  {detail.revisions.map((rev) => (
                    <div key={rev.id} className={cx("rev-item")}>
                      <div className={cx("rev-head")}>
                        <strong>v{rev.version}</strong>
                        <span>{fmtTime(rev.created_at)}</span>
                      </div>
                      <div className={cx("rev-summary")}>
                        {rev.delta?.summary_text || rev.headline || "版本快照"}
                      </div>
                      {rev.delta?.added_tags?.length ? (
                        <div className={cx("chips-row")}>
                          {rev.delta.added_tags.map((t) => (
                            <span key={t} className={cx("pill-ok")}>+{t}</span>
                          ))}
                        </div>
                      ) : null}
                      {rev.delta?.timeline_highlights?.length ? (
                        <div className={cx("header-sub")}>
                          近期时间线：{rev.delta.timeline_highlights.slice(0, 3).join(" ｜ ")}
                        </div>
                      ) : null}
                    </div>
                  ))}
                </div>
              )}
            </section>

            {detail.similar_entities.length > 0 ? (
              <section className={`card ${cx("detail-card")}`}>
                <h4 className={cx("section-title")}>
                  <span>以人搜人 · 相似实体推荐（Lookalike）</span>
                </h4>
                <div className={cx("similar-grid")}>
                  {detail.similar_entities.map((sim) => (
                    <div key={sim.entity_id} className={cx("similar-card")}>
                      <div className={cx("roster-top")}>
                        <strong>{sim.name}</strong>
                        <span className={cx("score-pill")}>{pct(sim.score)}</span>
                      </div>
                      {sim.headline ? (
                        <div className={cx("roster-headline")}>{sim.headline}</div>
                      ) : null}
                      <div className={cx("header-sub")}>
                        {sim.reasons.join("；") || "多维特征接近"}
                      </div>
                      <div className={cx("chips-row")}>
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => onSelectEntity(sim.entity_id)}
                        >
                          查看档案
                        </button>
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => onCompare([detail.id, sim.entity_id])}
                        >
                          并排对比
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              </section>
            ) : null}
          </>
        )}
      </div>
    </div>
  );
}
