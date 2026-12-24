"""多模态 Demo 区间检测：视觉为主（黑底终端/IDE）+ 字幕语义校准与白底兜底。

视觉特征（在归一化宽度的灰度图上计算，Pillow + NumPy）：
- dark_ratio:           mean(gray < dark_pixel_threshold)              —— 默认阈值 0.45
- edge_density:         相邻像素差分超过阈值的像素占比（细密文字/UI 边缘）—— 剔除纯黑过渡页/关机屏
- center_dark_ratio:    画面中心工作区的暗色像素占比                     —— 剔除仅黑边/标题栏的深色 PPT
- dark_neutral_ratio:   暗像素中低饱和（近黑/灰）的比例                   —— 可选过滤彩色暗背景 PPT
- bright_ratio:         亮像素（gray > 160）占比                          —— 剔除黑边浅色 PPT 内嵌终端截图等半亮画面
- blue_banner_ratio:    强蓝色主导像素占比                               —— 剔除带大块蓝页眉的暗色网页/彩色视频

字幕融合：
- visual:            视觉命中且区间字幕无 Demo 关键词
- visual+subtitle:   视觉命中且字幕命中关键词（或与高密度字幕区相邻合并）
- subtitle_suspect:  非黑底（含白底 IDE/浏览器实操）但连续 60s 内字幕关键词命中 >=3 次、
                     命中字幕条目 >=3 条、且至少 2 个不同关键词；供人工复核，默认不自动切片

合并与缓冲：
- 初始命中区间按教程顺序合并（间隔 <= merge_gap_sec，默认 90s）
- 过滤合并后总时长 < min_cluster_duration_sec（默认 20s）的孤立瞬时区间
- 加缓冲 [-15s, +30s] 并裁剪到 [0, duration]；缓冲后发生重叠的区间再次合并
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import numpy as np
from PIL import Image

from .api_client import Snapshot, SubtitleItem

logger = logging.getLogger(__name__)

_RESERVED_WINDOWS_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

@dataclass
class DetectorConfig:
    dark_ratio_threshold: float = 0.45
    dark_pixel_threshold: int = 60
    analysis_width: int = 480
    edge_gradient_threshold: float = 20.0
    min_edge_density: float = 0.02
    center_crop: tuple[float, float, float, float] = (0.08, 0.08, 0.92, 0.92)
    min_center_dark_ratio: float = 0.45
    min_dark_neutral_ratio: float = 0.0
    bright_pixel_threshold: int = 160
    max_bright_ratio: float = 0.33
    max_blue_banner_ratio: float = 0.04
    merge_gap_sec: float = 90.0
    min_cluster_duration_sec: float = 20.0
    min_visual_run_sec: float = 6.0
    max_visual_shot_span_sec: float = 1200.0
    buffer_start_sec: float = 15.0
    buffer_end_sec: float = 30.0
    last_shot_max_sec: float = 60.0
    suspect_enabled: bool = True
    suspect_window_sec: float = 60.0
    suspect_min_hits: int = 3
    suspect_min_hit_items: int = 3
    suspect_min_distinct_keywords: int = 2
    suspect_auto_slice: bool = False
    suspect_max_shot_span_sec: float = 300.0
    image_workers: int = 6
    cache_thumbnails: bool = True
    demo_keywords: list[str] = field(default_factory=lambda: [
        "终端", "命令", "代码", "演示", "跑一下", "运行", "编译", "报错",
        "debug", "打印", "函数", "文件", "gcc", "python", "bash", "gdb", "ssh",
        "vim", "shell", "git", "源码", "源代码", "编辑器", "terminal", "function",
    ])

    @classmethod
    def from_dict(cls, raw: Optional[dict], *, dark_ratio_override: Optional[float] = None, image_workers: Optional[int] = None, cache_thumbnails: Optional[bool] = None) -> "DetectorConfig":
        raw = raw or {}
        suspect = raw.get("suspect") or {}
        kwargs: dict[str, Any] = {}
        simple_fields = [
            "dark_ratio_threshold", "dark_pixel_threshold", "analysis_width", "edge_gradient_threshold",
            "min_edge_density", "min_center_dark_ratio", "min_dark_neutral_ratio", "bright_pixel_threshold",
            "max_bright_ratio", "max_blue_banner_ratio", "merge_gap_sec",
            "min_cluster_duration_sec", "min_visual_run_sec", "max_visual_shot_span_sec", "buffer_start_sec", "buffer_end_sec", "last_shot_max_sec",
        ]
        for k in simple_fields:
            if k in raw and raw[k] is not None:
                kwargs[k] = raw[k]
        if "center_crop" in raw and isinstance(raw["center_crop"], (list, tuple)) and len(raw["center_crop"]) == 4:
            kwargs["center_crop"] = tuple(float(x) for x in raw["center_crop"])
        if "demo_keywords" in raw and isinstance(raw["demo_keywords"], list):
            kws = [str(x).strip() for x in raw["demo_keywords"] if str(x).strip()]
            if kws:
                kwargs["demo_keywords"] = kws
        if dark_ratio_override is not None:
            kwargs["dark_ratio_threshold"] = float(dark_ratio_override)
        # suspect 子配置
        mapping = {
            "enabled": "suspect_enabled",
            "window_sec": "suspect_window_sec",
            "min_hits": "suspect_min_hits",
            "min_hit_items": "suspect_min_hit_items",
            "min_distinct_keywords": "suspect_min_distinct_keywords",
            "auto_slice": "suspect_auto_slice",
            "max_shot_span_sec": "suspect_max_shot_span_sec",
        }
        for k, attr in mapping.items():
            if k in suspect and suspect[k] is not None:
                kwargs[attr] = suspect[k]
        if image_workers is not None:
            kwargs["image_workers"] = image_workers
        if cache_thumbnails is not None:
            kwargs["cache_thumbnails"] = cache_thumbnails
        cfg = cls(**kwargs)
        cfg.dark_ratio_threshold = float(cfg.dark_ratio_threshold)
        cfg.dark_pixel_threshold = int(cfg.dark_pixel_threshold)
        cfg.analysis_width = max(64, int(cfg.analysis_width))
        cfg.edge_gradient_threshold = float(cfg.edge_gradient_threshold)
        cfg.min_edge_density = float(cfg.min_edge_density)
        cfg.center_crop = tuple(float(x) for x in cfg.center_crop)  # type: ignore[assignment]
        cfg.min_center_dark_ratio = float(cfg.min_center_dark_ratio)
        cfg.min_dark_neutral_ratio = float(cfg.min_dark_neutral_ratio)
        cfg.bright_pixel_threshold = int(cfg.bright_pixel_threshold)
        cfg.max_bright_ratio = float(cfg.max_bright_ratio)
        cfg.max_blue_banner_ratio = float(cfg.max_blue_banner_ratio)
        cfg.merge_gap_sec = float(cfg.merge_gap_sec)
        cfg.min_cluster_duration_sec = float(cfg.min_cluster_duration_sec)
        cfg.min_visual_run_sec = float(cfg.min_visual_run_sec)
        cfg.max_visual_shot_span_sec = float(cfg.max_visual_shot_span_sec)
        cfg.buffer_start_sec = float(cfg.buffer_start_sec)
        cfg.buffer_end_sec = float(cfg.buffer_end_sec)
        cfg.last_shot_max_sec = float(cfg.last_shot_max_sec)
        cfg.suspect_enabled = bool(cfg.suspect_enabled)
        cfg.suspect_window_sec = float(cfg.suspect_window_sec)
        cfg.suspect_min_hits = int(cfg.suspect_min_hits)
        cfg.suspect_min_hit_items = int(cfg.suspect_min_hit_items)
        cfg.suspect_min_distinct_keywords = int(cfg.suspect_min_distinct_keywords)
        cfg.suspect_auto_slice = bool(cfg.suspect_auto_slice)
        cfg.suspect_max_shot_span_sec = float(cfg.suspect_max_shot_span_sec)
        cfg.image_workers = max(1, int(cfg.image_workers))
        cfg.cache_thumbnails = bool(cfg.cache_thumbnails)
        cfg.demo_keywords = [str(x).strip() for x in cfg.demo_keywords if str(x).strip()]
        return cfg

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# 关键词匹配
# ---------------------------------------------------------------------------

class KeywordMatcher:
    """中英文混合 Demo 关键词匹配器；英文关键词按字母边界匹配，避免误伤子串。"""

    def __init__(self, keywords: Iterable[str]):
        self.keywords: list[str] = []
        self._patterns: list[tuple[str, re.Pattern]] = []
        seen = set()
        for kw in keywords:
            kw = str(kw).strip()
            if not kw:
                continue
            key = kw.casefold()
            if key in seen:
                continue
            seen.add(key)
            self.keywords.append(kw)
            if re.search(r"[A-Za-z]", kw):
                # 允许 "c code"/"gcc" 等英文词出现在中文粘连文本里，但不匹配更长英文单词
                pat = re.compile(r"(?<![A-Za-z])" + re.escape(kw) + r"(?![A-Za-z])", re.IGNORECASE)
            else:
                pat = re.compile(re.escape(kw))
            self._patterns.append((kw, pat))

    def match(self, text: str) -> dict[str, int]:
        out: dict[str, int] = {}
        if not text:
            return out
        for kw, pat in self._patterns:
            n = len(pat.findall(text))
            if n:
                out[kw] = n
        return out


def _range_stats(subtitles: list[SubtitleItem], per_item_matches: list[dict[str, int]], start: float, end: float) -> dict:
    counts: dict[str, int] = {}
    hit_items = 0
    hits_total = 0
    matched_items: list[tuple[SubtitleItem, dict[str, int]]] = []
    for item, m in zip(subtitles, per_item_matches):
        if item.end_sec <= start or item.start_sec >= end:
            continue
        if not m:
            continue
        hit_items += 1
        for kw, cnt in m.items():
            counts[kw] = counts.get(kw, 0) + cnt
            hits_total += cnt
        matched_items.append((item, m))
    return {
        "counts": counts,
        "hit_items": hit_items,
        "hits_total": hits_total,
        "matched_items": matched_items,
    }


def _find_suspect_dense_regions(subtitles: list[SubtitleItem], per_item_matches: list[dict[str, int]], cfg: DetectorConfig) -> list[dict]:
    """找出连续 window_sec 内字幕关键词密度极高的区域。"""
    if not cfg.suspect_enabled or not subtitles:
        return []
    n = len(subtitles)
    windows: list[tuple[float, float]] = []
    window = cfg.suspect_window_sec
    for i in range(n):
        t0 = subtitles[i].start_sec
        if not per_item_matches[i]:
            # 窗口从有命中的字幕开始才可能满足 min_hit_items>=1 的约束；仍允许从下一段起算
            continue
        counts: dict[str, int] = {}
        hit_items = 0
        hits_total = 0
        last_end = t0
        j = i
        while j < n and subtitles[j].start_sec < t0 + window + 1e-9:
            m = per_item_matches[j]
            if m:
                hit_items += 1
                for kw, cnt in m.items():
                    counts[kw] = counts.get(kw, 0) + cnt
                    hits_total += cnt
                last_end = max(last_end, subtitles[j].end_sec)
            j += 1
        if (
            hits_total >= cfg.suspect_min_hits
            and hit_items >= cfg.suspect_min_hit_items
            and len(counts) >= cfg.suspect_min_distinct_keywords
        ):
            windows.append((t0, last_end))
    if not windows:
        return []

    # 合并互相重叠的触发窗口，形成连续高密度区域
    windows.sort()
    merged: list[list[float]] = []
    for ws, we in windows:
        if not merged or ws > merged[-1][1] + 1e-6:
            merged.append([ws, we])
        else:
            merged[-1][1] = max(merged[-1][1], we)
    regions: list[dict] = []
    for ws, we in merged:
        st = _range_stats(subtitles, per_item_matches, ws, we)
        regions.append({
            "start_sec": round(ws, 3),
            "end_sec": round(we, 3),
            "hit_items": st["hit_items"],
            "hits": st["hits_total"],
            "keywords": st["counts"],
        })
    return regions


# ---------------------------------------------------------------------------
# 视觉特征
# ---------------------------------------------------------------------------

def _resize_rgb(rgb: Image.Image, target_width: int) -> Image.Image:
    w, h = rgb.size
    if w <= 0 or h <= 0:
        raise ValueError("invalid image size")
    nw = min(int(target_width), w)
    nh = max(1, int(round(h * nw / w)))
    if (nw, nh) == (w, h):
        return rgb
    return rgb.resize((nw, nh), Image.Resampling.BILINEAR)


def compute_features_from_pil(rgb: Image.Image, cfg: DetectorConfig) -> dict:
    """对一张 RGB 图像计算暗色/边缘/工作区特征。"""
    small = _resize_rgb(rgb.convert("RGB"), cfg.analysis_width)
    arr = np.asarray(small, dtype=np.float32)
    ah, aw = arr.shape[:2]
    gray = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
    dark_mask = gray < cfg.dark_pixel_threshold
    dark_ratio = float(dark_mask.mean())

    x0f, y0f, x1f, y1f = cfg.center_crop
    cx0 = max(0, min(aw - 1, int(round(aw * x0f))))
    cx1 = max(cx0 + 1, min(aw, int(round(aw * x1f))))
    cy0 = max(0, min(ah - 1, int(round(ah * y0f))))
    cy1 = max(cy0 + 1, min(ah, int(round(ah * y1f))))
    center_dark_ratio = float(dark_mask[cy0:cy1, cx0:cx1].mean())

    gx = np.abs(np.diff(gray, axis=1))
    gy = np.abs(np.diff(gray, axis=0))
    # 相邻像素差分大于阈值的像素占比（横纵平均）
    edge_density = float(0.5 * ((gx > cfg.edge_gradient_threshold).mean() + (gy > cfg.edge_gradient_threshold).mean()))

    if dark_mask.any():
        rgb_dark = arr[dark_mask]
        chroma = rgb_dark.max(axis=1) - rgb_dark.min(axis=1)
        dark_neutral_ratio = float((chroma < 25.0).mean())
    else:
        dark_neutral_ratio = 0.0

    # 亮像素占比：过滤"黑边/浅色 PPT 内嵌终端截图"这类半亮半暗画面（亮区常 > 33%）
    bright_ratio = float((gray > cfg.bright_pixel_threshold).mean())
    # 蓝横幅占比：过滤带大块亮蓝色页眉的暗色网页（如实验指导网站）与彩色视频画面
    rch, gch, bch = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    blue_banner_ratio = float(((bch > rch + 35.0) & (bch > gch + 15.0) & (bch > 70.0)).mean())

    # 诊断用：中心区域边缘密度、中心亮像素比例
    cgx = np.abs(np.diff(gray[cy0:cy1, cx0:cx1], axis=1))
    cgy = np.abs(np.diff(gray[cy0:cy1, cx0:cx1], axis=0))
    center_edge_density = float(0.5 * ((cgx > cfg.edge_gradient_threshold).mean() + (cgy > cfg.edge_gradient_threshold).mean())) if cgx.size and cgy.size else 0.0

    reasons: list[str] = []
    if not math.isfinite(dark_ratio) or dark_ratio < cfg.dark_ratio_threshold:
        reasons.append(f"dark<{cfg.dark_ratio_threshold:.2f}")
    if edge_density < cfg.min_edge_density:
        reasons.append(f"edge<{cfg.min_edge_density:.3f}")
    if center_dark_ratio < cfg.min_center_dark_ratio:
        reasons.append(f"center<{cfg.min_center_dark_ratio:.2f}")
    if bright_ratio > cfg.max_bright_ratio:
        reasons.append(f"bright>{cfg.max_bright_ratio:.2f}")
    if blue_banner_ratio > cfg.max_blue_banner_ratio:
        reasons.append(f"blue>{cfg.max_blue_banner_ratio:.3f}")
    if cfg.min_dark_neutral_ratio > 0 and dark_neutral_ratio < cfg.min_dark_neutral_ratio:
        reasons.append("colored-dark")
    return {
        "dark_ratio": round(dark_ratio, 4),
        "edge_density": round(edge_density, 4),
        "center_dark_ratio": round(center_dark_ratio, 4),
        "dark_neutral_ratio": round(dark_neutral_ratio, 4),
        "bright_ratio": round(bright_ratio, 4),
        "blue_banner_ratio": round(blue_banner_ratio, 4),
        "center_edge_density": round(center_edge_density, 4),
        "visual_hit": len(reasons) == 0,
        "visual_reject_reasons": reasons,
        "analysis_width": aw,
        "analysis_height": ah,
    }


def compute_features_from_image(image: Image.Image, cfg: DetectorConfig) -> dict:
    return compute_features_from_pil(image, cfg)


def compute_features_from_bytes(data: bytes, cfg: DetectorConfig) -> dict:
    import io
    with Image.open(io.BytesIO(data)) as im:
        return compute_features_from_pil(im, cfg)


def _load_snapshot_features(
    snapshots: list[Snapshot],
    download_fn: Callable[[str], bytes],
    cache_dir: Optional[Path],
    sub_id: str,
    cfg: DetectorConfig,
    *,
    stop_event: Optional[threading.Event] = None,
) -> tuple[list[dict], int]:
    """并发下载/读取缓存缩略图并提取特征，返回 (按时间排序的 shot 特征列表, 失败数)。"""
    thumb_dir = (cache_dir / "thumbs" / str(sub_id)) if cache_dir is not None else None
    if thumb_dir is not None and cfg.cache_thumbnails:
        thumb_dir.mkdir(parents=True, exist_ok=True)

    def process(snap: Snapshot) -> Optional[dict]:
        if stop_event is not None and stop_event.is_set():
            return None
        sec = float(snap.relative_sec)
        cache_path = (thumb_dir / f"{int(round(sec)):06d}.jpg") if thumb_dir is not None else None
        data: Optional[bytes] = None
        if cfg.cache_thumbnails and cache_path is not None and cache_path.exists():
            try:
                if cache_path.stat().st_size > 512:
                    data = cache_path.read_bytes()
            except Exception:
                data = None
        if data is None:
            last_exc: Optional[Exception] = None
            for attempt in range(2):
                try:
                    data = download_fn(snap.img_url)
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    time.sleep(0.4 * (attempt + 1))
            if data is None:
                logger.warning("sub_id=%s 缩略图下载失败 sec=%.0f: %s", sub_id, sec, last_exc)
                return None
            if cfg.cache_thumbnails and cache_path is not None:
                try:
                    tmp = cache_path.with_name(cache_path.name + f".tmp.{os.getpid()}.{threading.get_ident()}")
                    tmp.write_bytes(data)
                    os.replace(tmp, cache_path)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("写缩略图缓存失败 %s: %s", cache_path, exc)
        try:
            feats = compute_features_from_bytes(data, cfg)
        except Exception as exc:  # noqa: BLE001
            logger.warning("sub_id=%s 缩略图解析失败 sec=%.0f: %s", sub_id, sec, exc)
            return None
        out = {"snap": snap, **feats, "cache_path": str(cache_path) if cache_path is not None else ""}
        return out

    workers = max(1, int(cfg.image_workers))
    results: list[Optional[dict]] = []
    if workers == 1 or len(snapshots) <= 1:
        for snap in snapshots:
            results.append(process(snap))
    else:
        with ThreadPoolExecutor(max_workers=min(workers, max(1, len(snapshots)))) as ex:
            results = list(ex.map(process, snapshots))
    failures = sum(1 for r in results if r is None)
    return [r for r in results if r is not None], failures


# ---------------------------------------------------------------------------
# 合并 / 命名 / 摘要
# ---------------------------------------------------------------------------

def _merge_segments(segments: list[dict], gap_sec: float) -> list[dict]:
    """按时间排序并合并间隔 <= gap_sec 的区间。"""
    if not segments:
        return []
    segs = sorted(segments, key=lambda x: (x["start_sec"], x["end_sec"]))
    merged: list[dict] = []
    for seg in segs:
        if not merged:
            merged.append(_copy_seg(seg))
            continue
        cur = merged[-1]
        if seg["start_sec"] - cur["end_sec"] <= gap_sec + 1e-9:
            cur["end_sec"] = max(cur["end_sec"], seg["end_sec"])
            cur["core_start_sec"] = min(cur["core_start_sec"], seg["core_start_sec"])
            cur["core_end_sec"] = max(cur["core_end_sec"], seg["core_end_sec"])
            cur["kinds"].update(seg["kinds"])
            cur["shot_indices"].update(seg["shot_indices"])
            cur["merged_by_gap"] = True
        else:
            merged.append(_copy_seg(seg))
    return merged


def _copy_seg(seg: dict) -> dict:
    return {
        "start_sec": float(seg["start_sec"]),
        "end_sec": float(seg["end_sec"]),
        "core_start_sec": float(seg.get("core_start_sec", seg["start_sec"])),
        "core_end_sec": float(seg.get("core_end_sec", seg["end_sec"])),
        "kinds": set(seg.get("kinds") or ()),
        "shot_indices": set(seg.get("shot_indices") or ()),
        "merged_by_gap": bool(seg.get("merged_by_gap", False)),
    }


def sanitize_slug(text: str, max_len: int = 40, fallback: str = "demo") -> str:
    """转成跨平台安全的文件名片段（保留中文/英文/数字，保留 2-3 个关键词用下划线连接）。"""
    s = str(text or "").strip()
    # 只保留 Unicode 字母数字（\w，含中文）、连字符；其余转下划线
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", s, flags=re.UNICODE)
    s = re.sub(r"_+", "_", s).strip("_-.")
    if len(s) > max_len:
        s = s[:max_len].rstrip("_-.")
    if not s:
        s = fallback
    if s.upper() in _RESERVED_WINDOWS_NAMES:
        s = "demo_" + s
    return s


def _truncate_text(text: str, max_len: int = 72) -> str:
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(t) > max_len:
        return t[: max_len - 1].rstrip("，。,.、；; ") + "…"
    return t


def _choose_label_and_summary(
    st: dict,
    subtitles: list[SubtitleItem],
    core_start: float,
    core_end: float,
    min_top_count_for_third: int = 2,
) -> tuple[str, list[str], str, str]:
    """根据区间字幕生成 (可读标签, 关键词列表, 摘要, 文件名 slug)。"""
    counts: dict[str, int] = dict(st.get("counts") or {})
    matched_items: list[tuple[SubtitleItem, dict[str, int]]] = list(st.get("matched_items") or [])
    # 首次出现顺序
    first_pos: dict[str, float] = {}
    for item, m in sorted(matched_items, key=lambda p: p[0].start_sec):
        for kw in m:
            if kw in counts and kw not in first_pos:
                first_pos[kw] = item.start_sec
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], first_pos.get(kv[0], 1e18), kv[0]))
    if len(ranked) <= 2:
        top = ranked
    else:
        # 前 2 个必然保留；第 3 个至少重复出现 min_top_count_for_third 次才加入，避免凑数
        top = ranked[:3] if ranked[2][1] >= min_top_count_for_third else ranked[:2]
    top_keywords = [kw for kw, _ in top]

    # 摘要：优先选命中最相关（命中词次数多）的 1-2 条字幕，按时间排序
    summary = ""
    if matched_items:
        def score(pair: tuple[SubtitleItem, dict[str, int]]) -> tuple:
            item, m = pair
            return (-sum(m.values()), -len(item.text), item.start_sec)
        picked = sorted(matched_items, key=score)[:2]
        picked.sort(key=lambda p: p[0].start_sec)
        parts, seen = [], set()
        for item, _ in picked:
            t = _truncate_text(item.text, 72)
            if t and t not in seen:
                seen.add(t)
                parts.append(t)
        summary = " / ".join(parts)
    if not summary:
        # 无关键词命中的视觉区间：取区间内信息量较大的字幕
        inside = [it for it in subtitles if it.end_sec > core_start and it.start_sec < core_end and len(re.sub(r"\W", "", it.text)) >= 3]
        chosen = sorted(inside, key=lambda it: (-len(re.sub(r"\W", "", it.text)), it.start_sec))[:2]
        chosen.sort(key=lambda it: it.start_sec)
        parts, seen = [], set()
        for it in chosen:
            t = _truncate_text(it.text, 72)
            if t and t not in seen:
                seen.add(t)
                parts.append(t)
        summary = " / ".join(parts)
    if len(summary) > 170:
        summary = summary[:169].rstrip() + "…"

    label = "_".join(top_keywords)
    if not label:
        # 没有技术关键词：保留最相关的一句短语清洗为文件名
        phrase = ""
        if matched_items:
            phrase = matched_items[0][0].text
        else:
            inside = [it for it in subtitles if it.end_sec > core_start and it.start_sec < core_end and len(re.sub(r"\W", "", it.text)) >= 4]
            if inside:
                best = max(inside, key=lambda it: (len(re.sub(r"\W", "", it.text)), -it.start_sec))
                phrase = best.text
        label = _truncate_text(phrase, 24).strip("，。,.、；;：: ") or "demo"
    slug = sanitize_slug(label, max_len=40, fallback="demo")
    return label, top_keywords, summary, slug


def _select_keywords_from_counts(counts: dict[str, int]) -> list[str]:
    return [kw for kw, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]


def _empty_result() -> dict:
    return {"intervals": [], "shots": [], "snapshot_count": 0, "analyzed_count": 0, "image_failures": 0, "visual_hit_count": 0, "suspect_hit_count": 0, "dense_regions": []}


def detect_demo_intervals(
    *,
    sub_id: str,
    duration_sec: float,
    snapshots: list[Snapshot],
    subtitles: list[SubtitleItem],
    download_fn: Callable[[str], bytes],
    cache_dir: Optional[Path],
    options: Optional[dict] = None,
    dark_ratio_override: Optional[float] = None,
    image_workers: Optional[int] = None,
    cache_thumbnails: Optional[bool] = None,
    stop_event: Optional[threading.Event] = None,
) -> dict:
    """执行检测并返回结构化结果（intervals + 每张截图特征 shots）。"""
    cfg = DetectorConfig.from_dict(options, dark_ratio_override=dark_ratio_override, image_workers=image_workers, cache_thumbnails=cache_thumbnails)
    dur = float(duration_sec or 0.0)
    if not snapshots:
        return _empty_result()

    # 1) 下载/读取缓存并计算视觉特征
    analyzed, failures = _load_snapshot_features(snapshots, download_fn, cache_dir, str(sub_id), cfg, stop_event=stop_event)
    if not analyzed:
        return {**_empty_result(), "snapshot_count": len(snapshots), "image_failures": failures}
    if dur <= 0:
        dur = float(analyzed[-1]["snap"].relative_sec) + cfg.last_shot_max_sec

    # 2) 每张截图的默认持续区间 [sec_i, sec_{i+1}]；最后一张 [sec, min(sec+60, duration)]
    shots: list[dict] = []
    for i, a in enumerate(analyzed):
        snap: Snapshot = a["snap"]
        sec = float(snap.relative_sec)
        if i + 1 < len(analyzed):
            end = float(analyzed[i + 1]["snap"].relative_sec)
        else:
            end = min(sec + cfg.last_shot_max_sec, dur)
        if end <= sec:
            end = min(sec + 0.5, dur) if sec < dur else sec + 0.5
        shots.append({
            "index": i,
            "sec": sec,
            "end_sec": end,
            "img_url": snap.img_url,
            "dark_ratio": float(a["dark_ratio"]),
            "edge_density": float(a["edge_density"]),
            "center_dark_ratio": float(a["center_dark_ratio"]),
            "dark_neutral_ratio": float(a["dark_neutral_ratio"]),
            "bright_ratio": float(a.get("bright_ratio", 0.0)),
            "blue_banner_ratio": float(a.get("blue_banner_ratio", 0.0)),
            "center_edge_density": float(a.get("center_edge_density", 0.0)),
            "visual_hit": bool(a["visual_hit"]),
            "visual_reject_reasons": list(a.get("visual_reject_reasons") or []),
            "suspect_hit": False,
            "cache_path": a.get("cache_path", ""),
        })

    matcher = KeywordMatcher(cfg.demo_keywords)
    per_item_matches = [matcher.match(it.text) for it in subtitles]

    # 3) 初始视觉命中区间：连续 visual_hit 的截图，每段为 [sec_i, end_sec_last]
    raw_segments: list[dict] = []
    visual_indices = [s["index"] for s in shots if s["visual_hit"]]
    vis_runs: list[list[int]] = []
    for idx in visual_indices:
        if vis_runs and idx == vis_runs[-1][-1] + 1:
            vis_runs[-1].append(idx)
        else:
            vis_runs.append([idx])
    for run in vis_runs:
        # 截图服务长时间未更新（单张截图跨度 > max_visual_shot_span_sec）时，不能用一张陈旧截图代表几十分钟的区间。
        # 注意：真实终端/VM 演示期间 PPT 截图服务可能长时间不出新图，10 分钟内跨度属于正常，故该阈值单独设为 1200s。
        short_run = [i for i in run if (shots[i]["end_sec"] - shots[i]["sec"]) <= cfg.max_visual_shot_span_sec + 1e-9]
        if len(short_run) != len(run):
            logger.debug("sub_id=%s 跳过跨度过大的视觉命中截图（>%.0fs）: %s", sub_id, cfg.max_visual_shot_span_sec,
                         [(shots[i]["sec"], shots[i]["end_sec"]) for i in run if i not in short_run])
        if not short_run:
            continue
        run = short_run
        start = shots[run[0]]["sec"]
        end = shots[run[-1]]["end_sec"]
        # 过滤孤立瞬时黑屏（例如 3 秒的关机/切屏/休息画面），避免其与邻近字幕兜底段合并后污染区间
        if (end - start) < cfg.min_visual_run_sec - 1e-9:
            logger.debug("sub_id=%s 过滤仅 %.1fs 的孤立视觉命中 run@%.0fs", sub_id, end - start, start)
            continue
        raw_segments.append({
            "start_sec": start, "end_sec": end,
            "core_start_sec": start, "core_end_sec": end,
            "kinds": {"visual"}, "shot_indices": set(run),
        })

    # 4) 字幕高密度区 + 非黑底白底兜底（subtitle_suspect）
    dense_regions = _find_suspect_dense_regions(subtitles, per_item_matches, cfg)
    suspect_shot_indices: set[int] = set()
    if dense_regions:
        for region in dense_regions:
            rs, re_ = region["start_sec"], region["end_sec"]
            for s in shots:
                if s["visual_hit"] or s["index"] in suspect_shot_indices:
                    continue
                # 只对非黑底（dark_ratio 未达阈值）截图做字幕兜底；纯黑/深色 PPT 不在此列
                if s["dark_ratio"] >= cfg.dark_ratio_threshold:
                    continue
                if s["end_sec"] <= rs or s["sec"] >= re_:
                    continue
                # 截图跨度过大（AI 截图服务长时间未更新）时不强行用陈旧缩略图定位，避免浪费切片
                if (s["end_sec"] - s["sec"]) > cfg.suspect_max_shot_span_sec + 1e-9:
                    logger.debug("sub_id=%s 跳过跨度过大的字幕兜底截图 %.0f-%.0fs", sub_id, s["sec"], s["end_sec"])
                    continue
                # 该非黑底区间自身必须包含足够密集的关键词命中（而非仅靠区间边缘擦到高密度窗口）
                st_shot = _range_stats(subtitles, per_item_matches, s["sec"], s["end_sec"])
                if st_shot["hits_total"] >= cfg.suspect_min_hits and len(st_shot["counts"]) >= cfg.suspect_min_distinct_keywords:
                    suspect_shot_indices.add(s["index"])
        for s in shots:
            if s["index"] in suspect_shot_indices:
                s["suspect_hit"] = True
        # 按连续截图分组，得到字幕兜底初始区间
        suspect_sorted = sorted(suspect_shot_indices)
        sus_runs: list[list[int]] = []
        for idx in suspect_sorted:
            if sus_runs and idx == sus_runs[-1][-1] + 1:
                sus_runs[-1].append(idx)
            else:
                sus_runs.append([idx])
        for run in sus_runs:
            start = shots[run[0]]["sec"]
            end = shots[run[-1]]["end_sec"]
            if end <= start:
                continue
            raw_segments.append({
                "start_sec": start, "end_sec": end,
                "core_start_sec": start, "core_end_sec": end,
                "kinds": {"suspect"}, "shot_indices": set(run),
            })

    # 5) 间隔 <= merge_gap_sec 的命中区间合并（兼容写代码时短暂切回 PPT）
    merged = _merge_segments(raw_segments, cfg.merge_gap_sec)
    # 6) 过滤合并后总时长 < min_cluster_duration_sec 的孤立瞬时区间
    kept = [c for c in merged if (c["end_sec"] - c["start_sec"]) >= cfg.min_cluster_duration_sec - 1e-9]
    dropped = len(merged) - len(kept)
    if dropped:
        logger.debug("sub_id=%s 过滤 %d 个短于 %.0fs 的孤立命中区间", sub_id, dropped, cfg.min_cluster_duration_sec)

    # 7) 加缓冲 [-buffer_start, +buffer_end]，裁剪到 [0, duration]
    buffered: list[dict] = []
    for c in kept:
        bs = max(0.0, c["core_start_sec"] - cfg.buffer_start_sec)
        be = min(dur, c["core_end_sec"] + cfg.buffer_end_sec)
        if be <= bs:
            continue
        buffered.append({
            "start_sec": bs, "end_sec": be,
            "core_start_sec": c["core_start_sec"], "core_end_sec": c["core_end_sec"],
            "kinds": set(c["kinds"]), "shot_indices": set(c["shot_indices"]),
            "merged_by_gap": c.get("merged_by_gap", False),
        })
    # 8) 缓冲后产生重叠（或首尾相接）的区间再次合并
    final_clusters: list[dict] = []
    for seg in sorted(buffered, key=lambda x: (x["start_sec"], x["end_sec"])):
        if not final_clusters:
            final_clusters.append(_copy_seg(seg))
            continue
        cur = final_clusters[-1]
        if seg["start_sec"] <= cur["end_sec"] + 1e-9:
            cur["end_sec"] = max(cur["end_sec"], seg["end_sec"])
            cur["core_start_sec"] = min(cur["core_start_sec"], seg["core_start_sec"])
            cur["core_end_sec"] = max(cur["core_end_sec"], seg["core_end_sec"])
            cur["kinds"].update(seg["kinds"])
            cur["shot_indices"].update(seg["shot_indices"])
            cur["merged_by_gap"] = True
        else:
            final_clusters.append(_copy_seg(seg))

    # 9) 汇总每个区间：置信来源、代表帧、字幕摘要、自动命名
    intervals: list[dict] = []
    for cl in final_clusters:
        core_start = float(cl["core_start_sec"])
        core_end = float(cl["core_end_sec"])
        idxs = sorted(i for i in cl["shot_indices"] if 0 <= i < len(shots))
        tagged = [shots[i] for i in idxs]
        if not tagged:
            continue
        had_visual = "visual" in cl["kinds"]
        had_suspect = "suspect" in cl["kinds"]
        st = _range_stats(subtitles, per_item_matches, core_start, core_end)
        hits_total = st["hits_total"]

        if had_visual and had_suspect:
            source = "visual+subtitle"
        elif had_visual:
            source = "visual+subtitle" if hits_total > 0 else "visual"
        else:
            source = "subtitle_suspect"

        # 代表截图：visual 取最"像终端/IDE"的命中帧；suspect 取区间内关键词命中数最多的帧
        if had_visual:
            vis_tagged = [s for s in tagged if s["visual_hit"]] or tagged
            rep = max(vis_tagged, key=lambda s: (s["dark_ratio"], s["center_edge_density"], s["edge_density"], -s["sec"]))
        else:
            def sus_score(s: dict) -> tuple:
                m = _range_stats(subtitles, per_item_matches, s["sec"], s["end_sec"])
                return (m["hits_total"], m["hit_items"], s["edge_density"], s["center_edge_density"], -s["sec"])
            rep = max(tagged, key=sus_score)

        label, top_keywords, summary, slug = _choose_label_and_summary(st, subtitles, core_start, core_end)

        dark_values = [s["dark_ratio"] for s in tagged]
        edge_values = [s["edge_density"] for s in tagged]
        cdr_values = [s["center_dark_ratio"] for s in tagged]
        core_dur = max(1e-6, core_end - core_start)
        evidence_regions = [r for r in dense_regions if r["start_sec"] < core_end and r["end_sec"] > core_start]
        intervals.append({
            "type": source,
            "source": source,
            "start_sec": round(float(cl["start_sec"]), 3),
            "end_sec": round(float(cl["end_sec"]), 3),
            "duration_sec": round(float(cl["end_sec"]) - float(cl["start_sec"]), 3),
            "core_start_sec": round(core_start, 3),
            "core_end_sec": round(core_end, 3),
            "dark_ratio": round(float(max(dark_values)), 4),
            "mean_dark_ratio": round(float(sum(dark_values) / len(dark_values)), 4),
            "edge_density": round(float(max(edge_values)), 4),
            "mean_edge_density": round(float(sum(edge_values) / len(edge_values)), 4),
            "center_dark_ratio": round(float(max(cdr_values)), 4),
            "subtitle_hits": int(st["hits_total"]),
            "subtitle_hit_items": int(st["hit_items"]),
            "keyword_counts": dict(sorted(st["counts"].items(), key=lambda kv: (-kv[1], kv[0]))),
            "distinct_keywords": top_keywords,
            "all_keywords": _select_keywords_from_counts(st["counts"]),
            "keyword_density_per_min": round(hits_total / (core_dur / 60.0), 3),
            "subtitle_summary": summary,
            "label": label,
            "slug": slug,
            "thumb_sec": rep["sec"],
            "thumb_url": rep["img_url"],
            "shot_indices": idxs,
            "shot_count": len(idxs),
            "merged_by_gap": bool(cl.get("merged_by_gap", False)),
            "dense_regions": evidence_regions,
        })

    intervals.sort(key=lambda x: (x["start_sec"], x["end_sec"]))
    # 回填 shots 中哪些属于最终区间（方便报告/体检）
    for it in intervals:
        for i in it["shot_indices"]:
            shots[i].setdefault("interval_labels", []).append(it["label"])

    result = {
        "intervals": intervals,
        "shots": shots,
        "snapshot_count": len(snapshots),
        "analyzed_count": len(analyzed),
        "image_failures": failures,
        "visual_hit_count": len(visual_indices),
        "suspect_hit_count": len(suspect_shot_indices),
        "dense_regions": dense_regions,
        "duration_sec": round(dur, 3),
    }
    _log_summary(sub_id, result)
    return result


def _log_summary(sub_id: str, result: dict) -> None:
    intervals = result.get("intervals") or []
    if not intervals:
        logger.info("sub_id=%s 未检测到 Demo 区间（截图 %d 张，视觉命中 %d，字幕高密度区 %d）", sub_id, result.get("analyzed_count", 0), result.get("visual_hit_count", 0), len(result.get("dense_regions") or []))
        return
    logger.info("sub_id=%s 检测到 %d 个 Demo 区间（截图 %d 张，视觉命中 %d 帧，字幕高密度区 %d）", sub_id, len(intervals), result.get("analyzed_count", 0), result.get("visual_hit_count", 0), len(result.get("dense_regions") or []))
    for it in intervals:
        logger.info("  [%s] %s-%s (%.1fs) dark=%.3f edge=%.3f hits=%d label=%s", it["source"], _fmt_sec(it["start_sec"]), _fmt_sec(it["end_sec"]), it["duration_sec"], it["dark_ratio"], it["edge_density"], it["subtitle_hits"], it["label"])
        summary = str(it.get("subtitle_summary") or "").strip()
        if summary:
            logger.info("    字幕摘要: %s", summary[:130] + ("…" if len(summary) > 130 else ""))


def _fmt_sec(sec: float) -> str:
    s = max(0, int(round(sec)))
    return f"{s // 60:02d}:{s % 60:02d}"
