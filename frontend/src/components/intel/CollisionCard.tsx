import type { IntelCollision } from "../../types";
import Icon from "../ui/Icon";
import { COLLISION_TYPE_META, cx, pct } from "./constants";

export default function CollisionCard({
  collision: col,
  onAction,
  onCompare,
}: {
  collision: IntelCollision;
  onAction: (
    col: IntelCollision,
    status: "confirmed" | "dismissed" | "new",
    mergeAccount?: boolean,
  ) => void;
  onCompare: (ids: string[]) => void;
}) {
  const meta = COLLISION_TYPE_META[col.collision_type] || {
    label: col.collision_type,
    tone: "accent" as const,
  };
  const isNodeTarget = col.target_type === "node";
  const statusCls =
    col.status === "new"
      ? "collision-card-new"
      : col.status === "confirmed"
        ? "collision-card-confirmed"
        : "collision-card-dismissed";

  return (
    <div className={cx("collision-card", statusCls)}>
      <div className={cx("collision-top")}>
        <div className={cx("collision-title")}>
          <span
            className={cx(
              meta.tone === "warn"
                ? "pill-warn"
                : meta.tone === "ok"
                  ? "pill-ok"
                  : "pill-accent",
            )}
          >
            {meta.label}
          </span>
          <span>{col.title}</span>
        </div>
        <div className={cx("chips-row")}>
          <span className={cx("score-pill")}>匹配度 {pct(col.score)}</span>
          <span className="chip">
            {col.status === "new"
              ? "待核查"
              : col.status === "confirmed"
                ? "已确认"
                : "已忽略"}
          </span>
        </div>
      </div>
      <div className={cx("collision-summary")}>{col.summary}</div>
      <div className={cx("collision-actions")}>
        {col.status !== "confirmed" ? (
          <>
            <button
              type="button"
              className="btn btn-sm btn-primary"
              onClick={() => onAction(col, "confirmed")}
            >
              <Icon name="check" size={12} />
              确认关联
            </button>
            {isNodeTarget ? (
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => onAction(col, "confirmed", true)}
              >
                <Icon name="link" size={12} />
                确认并归并账号
              </button>
            ) : null}
          </>
        ) : null}
        {!isNodeTarget ? (
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => onCompare([col.entity_a, col.entity_b])}
          >
            <Icon name="layers" size={12} />
            并排对比
          </button>
        ) : null}
        {col.status !== "dismissed" ? (
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => onAction(col, "dismissed")}
          >
            忽略
          </button>
        ) : (
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => onAction(col, "new")}
          >
            恢复待核查
          </button>
        )}
      </div>
    </div>
  );
}
