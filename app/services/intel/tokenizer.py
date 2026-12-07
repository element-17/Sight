"""
零依赖中英文高信息量线索词元抽取器（用于 FTS5 增强、语料级 IDF 碰撞与圈层主题标签）。
"""
from __future__ import annotations

from collections import Counter
import hashlib
import re
from typing import Optional, Sequence

STOPWORDS = frozenset(
    {
        "的", "了", "在", "是", "我", "有", "和", "就", "不", "人", "都", "一", "一个",
        "上", "也", "很", "到", "说", "要", "去", "你", "会", "着", "没有", "看", "好",
        "自己", "这", "那", "还", "把", "被", "给", "从", "但", "并", "或", "而", "与",
        "及", "等", "啊", "呢", "吧", "吗", "呀", "哦", "嗯", "哈哈", "哈哈哈", "哈哈哈哈",
        "今天", "明天", "昨天", "现在", "时候", "什么", "怎么", "为什么", "可以", "因为",
        "所以", "如果", "但是", "还是", "就是", "不是", "这个", "那个", "这样", "那样",
        "转发", "微博", "转发微博", "分享", "动态", "视频", "点赞", "关注", "粉丝", "收藏",
        "歌单", "喜欢", "推荐", "点击", "查看", "更多", "网页", "链接", "图片", "评论",
        "回复", "发布", "笔记", "作品", "主页", "资料", "个人", "简介", "签名", "无标题",
        "默认", "系统", "未知", "用户", "账号", "平台", "大家", "一下", "真的", "感觉",
        "觉得", "希望", "生活", "日常", "记录", "打卡", "更新", "内容", "列表", "最近",
        "http", "https", "www", "com", "cn", "net", "org", "html", "htm", "the", "and",
        "for", "with", "this", "that", "from", "have", "are", "was", "were", "you", "your",
        "not", "but", "all", "can", "will", "just", "more", "about", "into", "out", "new",
        "true", "false", "null", "none", "video", "image", "music", "song", "playlist",
    }
)

_MENTION_RE = re.compile(r"@([\w\u4e00-\u9fff\-_.]{2,24})")
_HASHTAG_RE = re.compile(r"#([\w\u4e00-\u9fff\-_.]{2,24})#?")
_LATIN_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_\-.]{2,28}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_CJK_SPLIT_RE = re.compile(
    r"[的了在是我有和就不人都一上也很到说要去你会着没看好这那还把被给从但并或而与及等啊呢吧吗呀哦嗯]+"
)


def sha16(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def extract_salient_tokens(
    text: str,
    *,
    extra_tokens: Optional[Sequence[str]] = None,
    max_tokens: int = 48,
) -> list[str]:
    """抽取中英文高区分度线索词元（保留 @提及、#话题、结构化种子词及中文关键片段）。"""
    raw = str(text or "")
    counts: Counter[str] = Counter()

    def _add(tok: str, weight: int = 1) -> None:
        t = str(tok or "").strip().lower()
        t = t.strip(".,;:!?()[]{}\"'`~|/\\·—-_=+<>《》【】（）「」『』、，。！？：；")
        if len(t) < 2 or len(t) > 32 or t.isdigit() or t in STOPWORDS:
            return
        counts[t] += weight

    for seed in extra_tokens or ():
        s = str(seed or "").strip()
        if 2 <= len(s) <= 32:
            _add(s, weight=3)

    for m in _MENTION_RE.findall(raw):
        _add("@" + m, weight=3)
        _add(m, weight=2)

    for h in _HASHTAG_RE.findall(raw):
        _add(h, weight=3)

    for w in _LATIN_RE.findall(raw):
        if not w.lower().startswith(("http", "www.")):
            _add(w, weight=2)

    for run in _CJK_RUN_RE.findall(raw):
        for seg in _CJK_SPLIT_RE.split(run):
            seg = seg.strip()
            if len(seg) < 2:
                continue
            if len(seg) <= 6:
                _add(seg, weight=2)
                if len(seg) >= 4:
                    for n in (2, 3):
                        for i in range(0, len(seg) - n + 1):
                            _add(seg[i : i + n], weight=1)
            else:
                for n in (2, 3):
                    for i in range(0, min(len(seg) - n + 1, 24)):
                        _add(seg[i : i + n], weight=1)

    return [tok for tok, _ in counts.most_common(max_tokens)]
