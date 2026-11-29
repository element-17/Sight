import { Fragment } from "react";
import { classNames } from "../../classes";
import { PLATFORM_MAP } from "../../platforms";
import { fmtNum } from "../../utils";
import Icon from "../ui/Icon";
import UserAvatar from "../ui/UserAvatar";
import styles from "../ViewGraph.module.css";
import type { GraphScope } from "./scope";
const cx = classNames(styles);
export function GraphNodeCard({ scope }: { scope: GraphScope }) {
  const {
    selected,
    expandLimit,
    expandBusyIds,
    faceMatchBusyIds,
    faceScanBusyIds,
    selectedId,
    selectedFaces,
    selectedExpandMsg,
    selectedExpandMsgIsError,
    selectedProgText,
    selectedCounts,
    adoptTarget,
    startLinkFrom,
    hideSelectedNode,
    expandSocial,
    matchNodeFaces,
    scanAndMatchNodeFaces,
    setSelected,
    homeUrl,
    canExpandMore,
    SOCIAL_SUPPORT,
  } = scope;

  return (
    <>
      {selected ? (
        <div className={cx("vg-info card")}>
          <button
            className={cx("vg-info-x")}
            onClick={() => {
              setSelected(null);
            }}
          >
            <Icon name="x" size={11}></Icon>
          </button>
          <div className={cx("vg-info-head")}>
            <UserAvatar
              src={selected.avatarUrl}
              name={selected.nickname}
              size={44}
              color={PLATFORM_MAP[selected.platform]?.color}
            ></UserAvatar>
            <div className={cx("vg-info-name")}>
              <div className={cx("vg-info-nick")}>
                {selected.nickname || "未知用户"}
              </div>
              <div className={cx("vg-info-plat")}>
                <span
                  style={{ background: PLATFORM_MAP[selected.platform]?.color }}
                  className={cx("vg-chip-dot")}
                ></span>{" "}
                {PLATFORM_MAP[selected.platform]?.name || selected.platform}{" "}
                {Number(selected.fans) > 0 ? (
                  <span className={cx("vg-info-fans")}>
                    {fmtNum(Number(selected.fans))}
                    {" 粉丝"}
                  </span>
                ) : null}
              </div>
            </div>
          </div>
          <div className={cx("vg-info-uid")}>
            {"UID："}
            {selected.uid}
          </div>
          {selected.signature ? (
            <p className={cx("vg-info-sig")}>{selected.signature}</p>
          ) : null}
          {selectedCounts &&
          (selectedCounts.following || selectedCounts.followers) ? (
            <div className={cx("vg-info-soc")}>
              {" 图内关注 "}
              {selectedCounts.following}
              {" · 被关注 "}
              {selectedCounts.followers}
            </div>
          ) : null}
          <div className={cx("vg-info-actions")}>
            <button
              className={cx("btn btn-sm btn-primary")}
              onClick={() => {
                adoptTarget();
              }}
            >
              {"设为监测目标"}
            </button>
            {homeUrl(selected) ? (
              <a
                href={homeUrl(selected)}
                target="_blank"
                rel="noopener"
                className={cx("btn btn-sm")}
              >
                <Icon name="external" size={12}></Icon>
                {" 打开主页 "}
              </a>
            ) : null}
            <button
              title="把该账号与图中另一账号手动连为同一人（目标人物跨平台昵称不同时使用），点错可再点连线解除"
              className={cx("btn btn-sm")}
              onClick={() => {
                startLinkFrom(selected);
              }}
            >
              <Icon name="users" size={12}></Icon>
              {" 标记同人"}
            </button>
            <button
              title="自动采集该节点与附近 1 跳非大V节点的头像与作品图片，本地 ONNX 提取人像特征并比对建边"
              disabled={
                faceScanBusyIds.has(selectedId) ||
                faceMatchBusyIds.has(selectedId)
              }
              className={cx("btn btn-sm")}
              onClick={() => {
                scanAndMatchNodeFaces(true);
              }}
            >
              {faceScanBusyIds.has(selectedId) ? (
                <span className={cx("spinner spinner-sm")}></span>
              ) : null}
              {faceScanBusyIds.has(selectedId) ? "提脸中…" : "提脸并比对"}
            </button>
            <button
              title="直接拿已录入的人脸特征与附近 2 跳节点比对（不重新抓作品）"
              disabled={
                faceMatchBusyIds.has(selectedId) ||
                faceScanBusyIds.has(selectedId)
              }
              className={cx("btn btn-sm")}
              onClick={() => {
                matchNodeFaces("neighbors");
              }}
            >
              {faceMatchBusyIds.has(selectedId) ? (
                <span className={cx("spinner spinner-sm")}></span>
              ) : null}
              {faceMatchBusyIds.has(selectedId) ? "比对中…" : "仅比对已有"}
            </button>
            <button
              title="把该节点从图中移除（认为价值不大），仅通过它连入图的子节点会一并排除；可随时点击下方计数还原"
              className={cx("btn btn-sm vg-btn-danger")}
              onClick={() => {
                hideSelectedNode();
              }}
            >
              <Icon name="x" size={12}></Icon>
              {" 不看"}
            </button>
          </div>
          {SOCIAL_SUPPORT[selected.platform] ? (
            <Fragment>
              <div className={cx("vg-info-actions")}>
                <button
                  disabled={expandBusyIds.has(selectedId)}
                  className={cx("btn btn-sm")}
                  onClick={() => {
                    expandSocial("both");
                  }}
                >
                  {expandBusyIds.has(selectedId) ? (
                    <span className={cx("spinner spinner-sm")}></span>
                  ) : null}
                  {expandBusyIds.has(selectedId)
                    ? "展开中…"
                    : canExpandMore(selected)
                      ? "继续展开"
                      : "一键展开"}
                </button>
              </div>
              <p className={cx("vg-info-tip")}>
                {selectedProgText ? (
                  <Fragment>
                    {selectedProgText}
                    {"；"}
                  </Fragment>
                ) : null}
                {" 拉取该用户的关注+粉丝（关注各最多 "}
                {expandLimit}
                {" 人），并自动互查邻居之间的关注关系；可同时展开多个节点 "}
              </p>
            </Fragment>
          ) : (
            <p className={cx("vg-info-tip")}>
              {"该平台暂不支持获取关注/粉丝列表"}
            </p>
          )}
          {selectedFaces.length ? (
            <div className={cx("vg-face-section")}>
              <div className={cx("vg-face-head")}>
                {"已提取人像（"}
                {selectedFaces.length}
                {" 张）"}
              </div>
              <div className={cx("vg-face-strip")}>
                {selectedFaces.slice(0, 8).map((f) => {
                  const typeLabel =
                    f.media_type === "avatar"
                      ? "头像"
                      : f.media_type === "cover"
                        ? "作品封面"
                        : f.media_type === "frame"
                          ? "视频帧"
                          : "作品/动态";
                  const tip = `${typeLabel}${f.face_count > 1 ? ` · ${f.face_count}人合照` : ""}${f.is_primary ? " · 主脸" : ""}（清晰度 ${Math.round(f.quality_score * 100)}%）`;
                  return (
                    <div
                      key={f.id}
                      title={tip}
                      className={cx("vg-face-item", { primary: f.is_primary })}
                    >
                      {f.crop_url ? (
                        <img
                          src={f.crop_url}
                          alt={typeLabel}
                          className={cx("vg-face-thumb")}
                        />
                      ) : null}
                      {f.is_primary ? (
                        <span className={cx("vg-face-badge")}>主</span>
                      ) : null}
                    </div>
                  );
                })}
              </div>
            </div>
          ) : null}
          {selectedExpandMsg ? (
            <p
              className={cx("vg-info-msg", {
                "vg-info-err": selectedExpandMsgIsError,
              })}
            >
              {selectedExpandMsg}
            </p>
          ) : null}
        </div>
      ) : null}
    </>
  );
}
