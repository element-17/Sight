import type { IntelCollision } from "../../types";
import Icon from "../ui/Icon";
import CollisionCard from "./CollisionCard";
import { cx } from "./constants";

export default function CollisionsTab({
  collisions,
  loading,
  scanningAll,
  statusFilter,
  typeFilter,
  onStatusFilterChange,
  onTypeFilterChange,
  onRefresh,
  onScanAll,
  onAction,
  onCompare,
}: {
  collisions: IntelCollision[];
  loading: boolean;
  scanningAll: boolean;
  statusFilter: string;
  typeFilter: string;
  onStatusFilterChange: (val: string) => void;
  onTypeFilterChange: (val: string) => void;
  onRefresh: () => void;
  onScanAll: () => void;
  onAction: (
    col: IntelCollision,
    status: "confirmed" | "dismissed" | "new",
    mergeAccount?: boolean,
  ) => void;
  onCompare: (ids: string[]) => void;
}) {
  return (
    <section className={`card ${cx("detail-card")}`}>
      <div className={cx("header-top")}>
        <div className={cx("chips-row")}>
          <select
            aria-label="按碰撞状态筛选"
            className="input"
            style={{ width: 120 }}
            value={statusFilter}
            onChange={(e) => onStatusFilterChange(e.currentTarget.value)}
          >
            <option value="new">待核查</option>
            <option value="confirmed">已确认</option>
            <option value="dismissed">已忽略</option>
            <option value="all">全部状态</option>
          </select>
          <select
            aria-label="按碰撞维度筛选"
            className="input"
            style={{ width: 160 }}
            value={typeFilter}
            onChange={(e) => onTypeFilterChange(e.currentTarget.value)}
          >
            <option value="all">全部碰撞维度</option>
            <option value="shared_social">社交同圈</option>
            <option value="face_match">视觉撞脸/同框</option>
            <option value="keyword_overlap">稀有线索词重合</option>
            <option value="semantic_overlap">语义向量相似</option>
            <option value="identity_suspect">疑似未归档小号</option>
          </select>
          <button type="button" className="btn btn-sm" onClick={onRefresh}>
            刷新列表
          </button>
        </div>
        <button
          type="button"
          className="btn btn-sm btn-primary"
          disabled={scanningAll}
          onClick={onScanAll}
        >
          <Icon name="zap" size={13} />
          重新执行全库四维撞库
        </button>
      </div>

      {loading ? (
        <div className={cx("empty-state")}>正在读取跨目标碰撞信号…</div>
      ) : collisions.length === 0 ? (
        <div className={cx("empty-state")}>
          当前筛选条件下暂无碰撞记录。添加更多实体档案或点击「重新执行全库四维撞库」。
        </div>
      ) : (
        <div className={cx("collision-list")}>
          {collisions.map((col) => (
            <CollisionCard
              key={col.id}
              collision={col}
              onAction={onAction}
              onCompare={onCompare}
            />
          ))}
        </div>
      )}
    </section>
  );
}
