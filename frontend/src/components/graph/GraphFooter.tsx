import { Fragment } from "react";
import { classNames } from "../../classes";
import CookieModal from "../CookieModal";
import styles from "../ViewGraph.module.css";
import type { GraphScope } from "./scope";
const cx = classNames(styles);

export function GraphFooter({ scope }: { scope: GraphScope }) {
  const {
    result,
    cookieModal,
    hiddenCount,
    nodeCount,
    edgeCount,
    sameCount,
    followsCount,
    manualCount,
    faceSameCount,
    coAppearCount,
    onCookieSaved,
    setCookieOpen,
    restoreHidden,
  } = scope;

  return (
    <>
      {result ? (
        <div className={cx("vg-foot")}>
          <div className={cx("vg-foot-stats")}>
            <span className={cx("vg-foot-pill")}>
              {"平台 "}
              <b>{result.searched?.length ?? result.platforms.length}</b>
            </span>
            <span className={cx("vg-foot-pill")}>
              {"用户 "}
              <b>{nodeCount}</b>
            </span>
            <span className={cx("vg-foot-pill")}>
              {"关系 "}
              <b>{edgeCount}</b>
            </span>
            <span className={cx("vg-foot-detail")}>
              {"同名 "}
              {sameCount}
              {" · 关注 "}
              {followsCount}
              {manualCount ? (
                <Fragment>
                  {" · 手动同人 "}
                  {manualCount}
                </Fragment>
              ) : null}
              {faceSameCount ? (
                <Fragment>
                  {" · 面部同人 "}
                  {faceSameCount}
                </Fragment>
              ) : null}
              {coAppearCount ? (
                <Fragment>
                  {" · 合照同框 "}
                  {coAppearCount}
                </Fragment>
              ) : null}
            </span>
            {hiddenCount ? (
              <button
                type="button"
                title="把手动隐藏的节点恢复显示"
                className={cx("vg-restore")}
                onClick={() => {
                  restoreHidden();
                }}
              >
                {"已排除 "}
                {hiddenCount}
                {" 个节点，点击还原"}
              </button>
            ) : null}
          </div>
          <span className={cx("vg-foot-tip")}>
            {"滚轮缩放 · 拖拽画布/节点 · 长按左键框选多节点 · 点击节点展开关系"}
          </span>
        </div>
      ) : null}
      <CookieModal
        open={cookieModal.open}
        platform={cookieModal.platform}
        onClose={() => {
          setCookieOpen(false);
        }}
        onSaved={() => {
          onCookieSaved();
        }}
      ></CookieModal>
    </>
  );
}
