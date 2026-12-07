import { useEffect, useId, useState, type FormEvent, type RefObject } from "react";
import type { PlatformId } from "../../types";
import Icon from "../ui/Icon";
import { cx } from "./constants";

export interface CreateEntityPayload {
  name: string;
  headline: string;
  tags: string[];
  notes: string;
  watchlist: boolean;
  uids: Record<string, string>;
}

export default function CreateEntityDialog({
  dialogRef,
  panelUids,
  creating,
  onCreate,
}: {
  dialogRef: RefObject<HTMLDialogElement | null>;
  panelUids: Record<PlatformId, string>;
  creating: boolean;
  onCreate: (payload: CreateEntityPayload) => Promise<void>;
}) {
  const titleId = useId();
  const [name, setName] = useState("");
  const [headline, setHeadline] = useState("");
  const [tagsText, setTagsText] = useState("");
  const [notes, setNotes] = useState("");
  const [watchlist, setWatchlist] = useState(true);
  const [usePanelUids, setUsePanelUids] = useState(true);

  const boundCount = Object.values(panelUids).filter((v) =>
    String(v || "").trim(),
  ).length;

  // 原生 <dialog closedby="any"> 在 Safari 等旧浏览器的点击外部回退
  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg || "closedBy" in HTMLDialogElement.prototype) return;
    let pressedOutside = false;
    const isOutside = (e: PointerEvent) => {
      const r = dlg.getBoundingClientRect();
      return (
        e.clientX < r.left ||
        e.clientX > r.right ||
        e.clientY < r.top ||
        e.clientY > r.bottom
      );
    };
    const onDown = (e: PointerEvent) => {
      pressedOutside = isOutside(e);
    };
    const onUp = (e: PointerEvent) => {
      if (pressedOutside && isOutside(e)) dlg.close();
    };
    dlg.addEventListener("pointerdown", onDown);
    dlg.addEventListener("pointerup", onUp);
    return () => {
      dlg.removeEventListener("pointerdown", onDown);
      dlg.removeEventListener("pointerup", onUp);
    };
  }, [dialogRef]);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    const cleanName = name.trim();
    if (!cleanName) return;
    const uids: Record<string, string> = {};
    if (usePanelUids) {
      for (const [k, v] of Object.entries(panelUids)) {
        if (String(v || "").trim()) uids[k] = String(v).trim();
      }
    }
    const tags = tagsText
      .split(/[,，\s]+/)
      .map((t) => t.trim())
      .filter(Boolean);
    await onCreate({
      name: cleanName,
      headline: headline.trim(),
      tags,
      notes: notes.trim(),
      watchlist,
      uids,
    });
    setName("");
    setHeadline("");
    setTagsText("");
    setNotes("");
  }

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      className={cx("native-dialog")}
      {...({ closedby: "any" } as Record<string, string>)}
    >
      <div className={cx("dialog-head")}>
        <h1 id={titleId} className={cx("dialog-title")}>
          新建长期实体档案（Entity Dossier）
        </h1>
        <button
          type="button"
          className="btn btn-sm"
          aria-label="关闭对话框"
          onClick={() => dialogRef.current?.close()}
        >
          <Icon name="x" size={13} />
        </button>
      </div>
      <form onSubmit={(e) => void handleSubmit(e)}>
        <div className={cx("dialog-body")}>
          <label className={cx("dialog-field")}>
            <span>实体主称呼 *</span>
            <input
              type="text"
              className="input"
              autoFocus
              required
              placeholder="例如：张三 / 某创作者 / 目标代号"
              value={name}
              onChange={(e) => setName(e.currentTarget.value)}
            />
          </label>
          <label className={cx("dialog-field")}>
            <span>一句话核心画像（可选）</span>
            <input
              type="text"
              className="input"
              placeholder="例如：杭州独立开发者，胶片摄影爱好者"
              value={headline}
              onChange={(e) => setHeadline(e.currentTarget.value)}
            />
          </label>
          <label className={cx("dialog-field")}>
            <span>初始标签（空格或逗号分隔）</span>
            <input
              type="text"
              className="input"
              placeholder="如：前端 摄影 杭州 深夜活跃"
              value={tagsText}
              onChange={(e) => setTagsText(e.currentTarget.value)}
            />
          </label>
          <label className={cx("dialog-field")}>
            <span>人工情报备注</span>
            <textarea
              className="input"
              rows={3}
              placeholder="记录调研背景、重点关注线索…"
              value={notes}
              onChange={(e) => setNotes(e.currentTarget.value)}
            />
          </label>
          <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 13 }}>
            <input
              type="checkbox"
              checked={usePanelUids}
              onChange={(e) => setUsePanelUids(e.currentTarget.checked)}
            />
            自动导入当前工作台已绑定的平台 UID（{boundCount} 个）
          </label>
          <label style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 13 }}>
            <input
              type="checkbox"
              checked={watchlist}
              onChange={(e) => setWatchlist(e.currentTarget.checked)}
            />
            加入重点关注（Watchlist）
          </label>
        </div>
        <div className={cx("dialog-foot")}>
          <button
            type="button"
            className="btn"
            onClick={() => dialogRef.current?.close()}
          >
            取消
          </button>
          <button
            type="submit"
            className="btn btn-primary"
            disabled={creating || !name.trim()}
          >
            {creating ? "建档并撞库中…" : "创建档案并撞库"}
          </button>
        </div>
      </form>
    </dialog>
  );
}
