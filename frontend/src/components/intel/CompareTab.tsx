import { useId } from "react";
import type {
  IntelCommunitiesResponse,
  IntelCompareResponse,
  IntelEntitySummary,
} from "../../types";
import Icon from "../ui/Icon";
import { cx, pct } from "./constants";

export default function CompareTab({
  entities,
  compareIds,
  compareResult,
  comparing,
  communities,
  loadingCommunities,
  onToggleCompareId,
  onRunCompare,
  onReloadCommunities,
  onOpenEntity,
}: {
  entities: IntelEntitySummary[];
  compareIds: string[];
  compareResult: IntelCompareResponse | null;
  comparing: boolean;
  communities: IntelCommunitiesResponse | null;
  loadingCommunities: boolean;
  onToggleCompareId: (id: string) => void;
  onRunCompare: () => void;
  onReloadCommunities: () => void;
  onOpenEntity: (id: string) => void;
}) {
  const captionId = useId();

  return (
    <div className={cx("detail-col")}>
      <section className={`card ${cx("detail-card")}`}>
        <h4 className={cx("section-title")}>
          <span>多目标并排对比矩阵（选择 2~6 个实体）</span>
          <button
            type="button"
            className="btn btn-sm btn-primary"
            disabled={comparing || compareIds.length < 2}
            onClick={onRunCompare}
          >
            {comparing ? (
              <span className="spinner spinner-sm" />
            ) : (
              <Icon name="layers" size={12} />
            )}
            生成对比矩阵（已选 {compareIds.length}）
          </button>
        </h4>

        {entities.length < 2 ? (
          <div className={cx("header-sub")}>
            至少需要 2 个实体档案才可执行多目标对比。
          </div>
        ) : (
          <div className={cx("compare-picker")}>
            {entities.map((ent) => {
              const checked = compareIds.includes(ent.id);
              return (
                <button
                  key={ent.id}
                  type="button"
                  aria-pressed={checked}
                  className={cx("picker-chip", {
                    "picker-chip-selected": checked,
                  })}
                  onClick={() => onToggleCompareId(ent.id)}
                >
                  {checked ? "✓ " : "+ "}
                  {ent.name}
                </button>
              );
            })}
          </div>
        )}

        {compareResult ? (
          <>
            <div
              tabIndex={0}
              role="region"
              aria-labelledby={captionId}
              className={cx("table-wrapper")}
            >
              <table className={cx("compare-table")}>
                <caption id={captionId}>
                  实体两两关联对比矩阵（含最短社交路径、共享非大V联系人、稀有线索词与视觉匹配）
                </caption>
                <thead>
                  <tr>
                    <th scope="col">对比对象</th>
                    <th scope="col">最短图谱路径</th>
                    <th scope="col">共享非大V联系人</th>
                    <th scope="col">共同稀有线索词</th>
                    <th scope="col">语义 / 视觉匹配</th>
                  </tr>
                </thead>
                <tbody>
                  {compareResult.pairs.map((p) => (
                    <tr key={`${p.entity_a.id}-${p.entity_b.id}`}>
                      <th scope="row">
                        {p.entity_a.name} ↔ {p.entity_b.name}
                      </th>
                      <td data-label="最短图谱路径">
                        {p.hops !== null ? (
                          <>
                            <strong>{p.hops} 跳：</strong>
                            {p.shortest_path.map((n) => n.nickname).join(" → ")}
                          </>
                        ) : (
                          "4 跳内无直接连通"
                        )}
                      </td>
                      <td data-label="共享非大V联系人">
                        {p.shared_contacts_count > 0
                          ? `${p.shared_contacts_count} 人：${p.shared_contacts
                              .slice(0, 5)
                              .map((c) => c.nickname)
                              .join("、")}`
                          : "暂无"}
                      </td>
                      <td data-label="共同稀有线索词">
                        {p.shared_keywords.length > 0
                          ? p.shared_keywords.slice(0, 8).join("、")
                          : "暂无显著重合"}
                      </td>
                      <td data-label="语义 / 视觉匹配">
                        {p.semantic_similarity !== null
                          ? `语义 ${pct(p.semantic_similarity)}`
                          : "未启用稠密向量"}
                        {p.face_matches.length > 0
                          ? ` · 视觉 ${p.face_matches.length} 条`
                          : ""}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {compareResult.group_shared_contacts.length > 0 ||
            compareResult.group_shared_keywords.length > 0 ? (
              <div className={cx("chips-row")}>
                {compareResult.group_shared_contacts.slice(0, 8).map((c) => (
                  <span key={c.node_id} className={cx("pill-accent")}>
                    桥接联系人：{c.nickname} ({c.hit_entities}人共有)
                  </span>
                ))}
                {compareResult.group_shared_keywords.slice(0, 10).map((k) => (
                  <span key={k.token} className="tag">
                    #{k.token} ({k.hit_entities}人)
                  </span>
                ))}
              </div>
            ) : null}
          </>
        ) : null}
      </section>

      <section className={`card ${cx("detail-card")}`}>
        <h4 className={cx("section-title")}>
          <span>
            真实图谱隐性圈层发现（Label Propagation 社区聚类 · 共{" "}
            {communities?.total_communities ?? 0} 个圈层）
          </span>
          <button
            type="button"
            className="btn btn-sm"
            disabled={loadingCommunities}
            onClick={onReloadCommunities}
          >
            {loadingCommunities ? (
              <span className="spinner spinner-sm" />
            ) : (
              <Icon name="refresh" size={12} />
            )}
            重新聚类
          </button>
        </h4>

        {!communities || communities.communities.length === 0 ? (
          <div className={cx("empty-state")}>
            当前过滤大V后的有效关系边尚不足以形成聚类圈层；在「关系图谱」中展开非大V联系人后会自动涌现圈层结构。
          </div>
        ) : (
          <div className={cx("community-grid")}>
            {communities.communities.map((comm) => (
              <div key={comm.id} className={cx("community-card")}>
                <div className={cx("roster-top")}>
                  <strong>{comm.name}</strong>
                  <span className="chip">
                    {comm.size} 成员 · 密度 {comm.density}
                  </span>
                </div>
                {comm.entities.length > 0 ? (
                  <div className={cx("chips-row")}>
                    {comm.entities.map((e) => (
                      <button
                        key={e.id}
                        type="button"
                        className={cx("pill-accent")}
                        style={{ border: "none", cursor: "pointer" }}
                        onClick={() => onOpenEntity(e.id)}
                      >
                        档案：{e.name}
                      </button>
                    ))}
                  </div>
                ) : null}
                {comm.top_nodes.length > 0 ? (
                  <div className={cx("header-sub")}>
                    代表节点：
                    {comm.top_nodes
                      .slice(0, 6)
                      .map((n) => n.nickname)
                      .join("、")}
                  </div>
                ) : null}
                {comm.keywords.length > 0 ? (
                  <div className={cx("chips-row")}>
                    {comm.keywords.slice(0, 6).map((kw) => (
                      <span key={kw} className="tag">
                        {kw}
                      </span>
                    ))}
                  </div>
                ) : null}
              </div>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
