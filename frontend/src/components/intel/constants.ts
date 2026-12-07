import { classNames } from "../../classes";
import styles from "../ViewIntel.module.css";

export const cx = classNames(styles);

export type IntelTab = "dossiers" | "collisions" | "compare" | "search";

export const TAB_ORDER: IntelTab[] = [
  "dossiers",
  "collisions",
  "compare",
  "search",
];

export const COLLISION_TYPE_META: Record<
  string,
  { label: string; tone: "warn" | "accent" | "ok" }
> = {
  shared_social: { label: "社交同圈", tone: "accent" },
  face_match: { label: "视觉撞脸/同框", tone: "warn" },
  keyword_overlap: { label: "稀有线索词重合", tone: "accent" },
  semantic_overlap: { label: "语义向量相似", tone: "ok" },
  identity_suspect: { label: "疑似未归档小号", tone: "warn" },
};

export const SOURCE_TYPE_LABELS: Record<string, string> = {
  profile: "主页资料",
  content: "作品/歌单/仓库",
  event: "历史动态",
  record: "听歌/观看记录",
  timeline: "时间线变动",
  evidence: "侧写证据",
  claim: "双时态事实",
  report: "侧写报告",
  social_node: "图谱节点",
};

export const DIMENSION_LABELS: Record<string, string> = {
  overview: "核心概览",
  identity: "身份线索",
  location: "地域线索",
  interest: "兴趣偏好",
  activity: "行为节律",
  social: "社交圈层",
  style: "表达风格",
  general: "人工备注",
};

export function fmtTime(iso?: string): string {
  if (!iso) return "-";
  return String(iso).slice(0, 16).replace("T", " ");
}

export function pct(score: number): string {
  return `${Math.round(Math.max(0, Math.min(1, score)) * 100)}%`;
}
