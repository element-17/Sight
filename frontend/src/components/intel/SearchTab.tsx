import type { FormEvent } from "react";
import { PLATFORM_MAP } from "../../platforms";
import type { IntelSearchResponse } from "../../types";
import Icon from "../ui/Icon";
import { cx, fmtTime, pct, SOURCE_TYPE_LABELS } from "./constants";

export default function SearchTab({
  query,
  sourceType,
  result,
  searching,
  onQueryChange,
  onSourceTypeChange,
  onSubmit,
  onOpenEntity,
  onJumpPlatform,
}: {
  query: string;
  sourceType: string;
  result: IntelSearchResponse | null;
  searching: boolean;
  onQueryChange: (val: string) => void;
  onSourceTypeChange: (val: string) => void;
  onSubmit: (e?: FormEvent) => void;
  onOpenEntity: (entityId: string) => void;
  onJumpPlatform: (platform: string, uid: string) => void;
}) {
  return (
    <section className={`card ${cx("detail-card")}`}>
      <form className={cx("search-bar")} onSubmit={onSubmit}>
        <input
          type="search"
          className={`input ${cx("search-input")}`}
          aria-label="全库混合检索关键词"
          placeholder="检索全量历史快照、时间线、动态、歌单、图谱节点与侧写证据（如：杭州、富士胶片、某歌手/学校）…"
          value={query}
          onChange={(e) => onQueryChange(e.currentTarget.value)}
        />
        <select
          aria-label="按数据来源筛选"
          className="input"
          style={{ width: 150 }}
          value={sourceType}
          onChange={(e) => onSourceTypeChange(e.currentTarget.value)}
        >
          <option value="">全部来源类型</option>
          {Object.entries(SOURCE_TYPE_LABELS).map(([k, v]) => (
            <option key={k} value={k}>
              {v}
            </option>
          ))}
        </select>
        <button
          type="submit"
          className="btn btn-primary"
          disabled={searching || !query.trim()}
        >
          {searching ? (
            <span className="spinner spinner-sm" />
          ) : (
            <Icon name="search" size={14} />
          )}
          混合检索
        </button>
      </form>

      {result ? (
        <>
          <div className={cx("header-sub")}>
            命中 <strong>{result.total}</strong> 条记录 · 召回引擎：
            <strong>{result.backend}</strong>
            （FTS5 + IDF 词元 +{" "}
            {result.sqlite_vec_available ? "sqlite-vec" : "NumPy"} RRF 融合）
          </div>
          {result.hits.length === 0 ? (
            <div className={cx("empty-state")}>
              未命中匹配分块。可先点击顶部「同步全库索引」确保最新快照与节点已入库。
            </div>
          ) : (
            <div className={cx("hit-list")}>
              {result.hits.map((h) => (
                <div key={h.chunk_id} className={cx("hit-card")}>
                  <div className={cx("collision-top")}>
                    <div className={cx("collision-title")}>
                      <span className="chip">
                        {SOURCE_TYPE_LABELS[h.source_type] || h.source_type}
                      </span>
                      <span>{h.title}</span>
                    </div>
                    <div className={cx("chips-row")}>
                      {h.match_sources.map((ms) => (
                        <span key={ms} className="tag">
                          {ms}
                        </span>
                      ))}
                      <span className={cx("score-pill")}>
                        相关度 {pct(h.score)}
                      </span>
                    </div>
                  </div>
                  <div className={cx("hit-snippet")}>{h.snippet}</div>
                  <div className={cx("collision-actions")}>
                    {h.entity_id ? (
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => onOpenEntity(h.entity_id)}
                      >
                        打开实体档案：{h.entity_name || h.entity_id}
                      </button>
                    ) : null}
                    {h.platform && h.uid && PLATFORM_MAP[h.platform] ? (
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => onJumpPlatform(h.platform, h.uid)}
                      >
                        查看 {h.platform_name || h.platform} 主页
                      </button>
                    ) : null}
                    {h.event_time ? (
                      <span className={cx("metric-sub")}>
                        时间：{fmtTime(h.event_time)}
                      </span>
                    ) : null}
                  </div>
                </div>
              ))}
            </div>
          )}
        </>
      ) : (
        <div className={cx("empty-state")}>
          输入关键词即可跨全库历史快照、时间线与档案证据毫秒级召回（突破单次侧写 Top20 截断）。
        </div>
      )}
    </section>
  );
}
