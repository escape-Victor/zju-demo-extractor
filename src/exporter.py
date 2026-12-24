"""把整学期切片结果打包为可离线浏览的 HTML 合集 + MP4 + 缩略图（zip 内不含任何源码）。

用法（CLI）:
    python -m src.cli export --manifest "output/计算机系统Ⅱ/manifest.json" --zip "output/计算机系统Ⅱ_Demo合集.zip"

生成内容:
    <课程名>_Demo合集/
      index.html                 # 自包含 CSS/JS，双击即可离线播放
      videos/<sub_id>/01.mp4     # 每个 Demo 片段（远程无损切片产物）
      thumbs/<sub_id>/<sec>.jpg  # 代表缩略图
    <课程名>_Demo合集.zip        # 上述目录的 zip 包（顶层目录 + index.html + videos + thumbs）
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import shutil
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .api_client import ApiClient, ZjuError, save_json_atomic
from .reporter import sanitize_path_component
from .site_renderer import online_asset_name, render_html as render_site_html

logger = logging.getLogger(__name__)

CHINA_TZ = timezone(timedelta(hours=8))
WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
SOURCE_BADGE = {
    "visual": "终端 / IDE 视觉",
    "visual+subtitle": "终端 / IDE 实操",
    "subtitle_suspect": "白底实操 · 待复核",
}

# 少数“视觉命中但没有关键词计数”的片段（visual-only）字幕较口语化，自动标题会不达意；
# 下列人工审阅后的主题概括仅基于该片段字幕内容，用于提升最终 HTML 合集的可读性。
TOPIC_OVERRIDES: dict[tuple[str, int], dict[str, str]] = {
    ("2036414", 1): {
        "title": "CPU / GPU / NPU 访存、DMA 与缓存层次（终端演示）",
        "summary": "讲解 GPU/NPU 直接访问内存（DMA）与 CPU、内存之间的速度差异，以及 Cache 缓存层次如何提升系统性能。",
    },
    ("2036414", 4): {
        "title": "查看系统进程与内核线程（ps 终端演示）",
        "summary": "终端展示 Linux 系统进程 / 内核线程列表（ps 输出），随后课程进入课间休息。",
    },
    ("2036443", 4): {
        "title": "终端 / 系统实操演示",
        "summary": "该片段未匹配到清晰字幕要点，建议直接播放终端画面确认。",
    },
    ("2036472", 6): {
        "title": "课间休息提示与视频播放（非终端 Demo）",
        "summary": "老师宣布课间休息 5 分钟并准备播放一段视频；该片段为课间画面被视觉规则命中，非终端实操。",
    },
    ("2036472", 7): {
        "title": "课堂视频：麒麟芯片逻辑折叠与混合键合（非终端 Demo）",
        "summary": "播放芯片科普视频：麒麟 9050 Pro 逻辑折叠、3D 缓存堆叠、混合键合间距与功耗/时延收益。",
    },
    ("2036472", 9): {
        "title": "终端 / 系统实操演示（数据初始化问答）",
        "summary": "围绕变量存储位置与数据初始化（initialize the data）的课堂问答，画面为终端实操演示。",
    },
    ("2036531", 1): {
        "title": "终端实操：程序运行与结果演示",
        "summary": "运行程序并对输出做水平调整 / 观察，末尾演示修改 next x=-10 后的效果。",
    },
    ("2036543", 3): {
        "title": "RISC-V 中断与异常处理（实验文档演示）",
        "summary": "结合实验文档讲解中断与异常的使能、触发与处理流程，提示课后阅读相关章节。",
    },
    ("2036570", 3): {
        "title": "查看系统线程数量（终端 Demo）",
        "summary": "从线程缺乏内存保护的局限切入，现场演示查看当前系统上的线程数量与线程列表。",
    },
    ("2036584", 1): {
        "title": "查看系统线程（ps -eLf 终端演示）",
        "summary": "用 ps -eLf 查看系统全部线程：PID 与 LWP/线程号一一对应、同一进程可包含多个线程，并讨论首线程退出后进程号是否变化。",
    },
    ("2076375", 1): {
        "title": "跨架构获取用户栈指针（user stack pointer）",
        "summary": "对比不同架构获取栈指针的方式，介绍 Linux 为跨架构代码提供的 user stack pointer 辅助向量。",
    },
}

# 人工清洗后的主题标题、主题概括与字幕节选（按 "<sub_id>_<index>" 索引）。
# 原始 AI 字幕摘要保留在 manifest / cache 中，本文件只覆盖站点展示文本。
_TOPIC_TEXT_FILE = Path(__file__).with_name("topic_overrides.json")
try:
    _cleaned_topics = json.loads(_TOPIC_TEXT_FILE.read_text(encoding="utf-8"))
except Exception:  # noqa: BLE001
    _cleaned_topics = {}
for _clip_id, _override in _cleaned_topics.items():
    if not isinstance(_override, dict) or "_" not in str(_clip_id):
        continue
    _sub_id, _idx_txt = str(_clip_id).rsplit("_", 1)
    try:
        _idx = int(_idx_txt)
    except ValueError:
        continue
    TOPIC_OVERRIDES[(_sub_id, _idx)] = _override
_LEAD_FILLER_RE = re.compile(
    r"^(?:嗯+|啊+|呃+|哦+|好(?:的|吧|好好)?|然后呢?|所以呢?|那(?:个)?|就是|对对对?|行|OK|ok|喂+|这个)[，,、。.\s~～]*"
)


# ---------------------------------------------------------------------------
# 时间格式
# ---------------------------------------------------------------------------

def fmt_video_clock(sec: Any) -> str:
    """视频内时间：不足 1 小时用 MM:SS，否则 H:MM:SS。"""
    try:
        s = max(0, int(round(float(sec))))
    except (TypeError, ValueError):
        s = 0
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    return f"{h}:{m:02d}:{ss:02d}" if h else f"{m:02d}:{ss:02d}"


def fmt_clock_seconds(sec: Any) -> str:
    try:
        s = max(0, int(round(float(sec))))
    except (TypeError, ValueError):
        s = 0
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{ss:02d}"


def fmt_hms(sec: Any) -> str:
    try:
        s = max(0, int(round(float(sec))))
    except (TypeError, ValueError):
        s = 0
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    if h:
        return f"{h} 小时 {m:02d} 分 {ss:02d} 秒"
    if m:
        return f"{m} 分 {ss:02d} 秒"
    return f"{ss} 秒"


def fmt_hm(sec: Any) -> str:
    try:
        s = max(0, int(round(float(sec))))
    except (TypeError, ValueError):
        s = 0
    h, rem = divmod(s, 3600)
    m, _ = divmod(rem, 60)
    if h:
        return f"{h} 小时 {m:02d} 分"
    return f"{m} 分 {s % 60:02d} 秒"


def date_with_weekday(date_str: str) -> str:
    try:
        d = datetime.strptime(str(date_str)[:10], "%Y-%m-%d")
        return f"{d.strftime('%Y-%m-%d')}（{WEEKDAYS[d.weekday()]}）"
    except Exception:
        return str(date_str or "")


def epoch_clock(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=CHINA_TZ).strftime("%H:%M:%S")
    except Exception:
        return "—"


def epoch_datetime(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=CHINA_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "—"


# ---------------------------------------------------------------------------
# 字幕摘要与主题概括
# ---------------------------------------------------------------------------

def clean_utterance(text: str) -> str:
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    t = re.sub(r"[，,、]\s*(?=[，,、。；;])", "", t)
    for _ in range(3):
        nt = _LEAD_FILLER_RE.sub("", t).strip()
        if nt == t:
            break
        t = nt
    t = t.strip(" ，,、；;")
    return t


def truncate_text(text: str, max_len: int) -> str:
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(t) <= max_len:
        return t
    cut = t[: max_len - 1].rstrip("，。,.、；;：: ")
    # 尽量不截断英文单词
    if re.search(r"[A-Za-z0-9]$", cut) and len(t) > max_len and re.match(r"[A-Za-z0-9]", t[max_len - 1]):
        cut = cut.rsplit(" ", 1)[0].rstrip("，。,.、；;：: ")
    return cut + "…"


def _load_subtitle_cache(cache_dir: Optional[Path], sub_id: str) -> list[dict]:
    if cache_dir is None:
        return []
    p = cache_dir / "subtitles" / f"{sub_id}.json"
    if not p.exists():
        return []
    try:
        with open(p, "r", encoding="utf-8") as f:
            obj = json.load(f)
        items = obj.get("items") or []
        return [x for x in items if isinstance(x, dict) and x.get("text")]
    except Exception:
        return []


def _clip_subtitles(subtitles: list[dict], start: float, end: float) -> list[dict]:
    out = []
    for it in subtitles:
        try:
            s = float(it.get("start_sec") or 0)
            e = float(it.get("end_sec") or s)
        except (TypeError, ValueError):
            continue
        if e > start and s < end:
            out.append({"start": s, "end": e, "text": str(it.get("text") or "")})
    return out


def _extract_summary(subtitles_in_clip: list[dict], keywords: list[str]) -> str:
    """从片段核心区字幕中抽取 1–2 句信息量最大的话，清洗口头语后作为主题概括/字幕要点。"""
    cands: list[tuple[float, float, str]] = []
    seen = set()
    kws_lower = [k.lower() for k in keywords]
    for it in subtitles_in_clip:
        cleaned = clean_utterance(it["text"])
        plain = re.sub(r"\W", "", cleaned)
        if len(plain) < 10:
            continue
        if cleaned in seen:
            continue
        seen.add(cleaned)
        low = cleaned.lower()
        kw_hits = sum(low.count(k) for k in kws_lower)
        # 太长/太短降权；含关键词加权；避免纯语气句
        length = len(cleaned)
        len_score = 1.6 if 18 <= length <= 95 else (0.8 if length < 18 else 0.9)
        filler_penalty = 0.8 if re.match(r"^(?:对|嗯|啊|呃|好|行|谢谢|喂)", cleaned) else 0.0
        score = kw_hits * 3.0 + len_score - filler_penalty + min(length, 70) / 90.0
        if re.search(r"[A-Za-z]{3,}", cleaned):
            score += 0.3
        cands.append((score, it["start"], cleaned))
    if not cands:
        return ""
    cands.sort(key=lambda x: (-x[0], x[1]))
    picked = cands[:2]
    picked.sort(key=lambda x: x[1])
    parts = []
    for _, _, text in picked:
        t = truncate_text(text, 92)
        if parts and t in parts[-1]:
            continue
        parts.append(t)
    summary = "；".join(parts)
    summary = re.sub(r"[；;]+$", "", summary).strip()
    if summary and summary[-1] not in "。！？!?…":
        summary += "。"
    return truncate_text(summary, 190)


def build_topic(interval: dict, subtitles: list[dict]) -> dict:
    """生成 (topic_title, topic_summary, keywords[(kw,count)], subtitle_excerpt)。"""
    counts = interval.get("keyword_counts") or {}
    if not isinstance(counts, dict):
        counts = {}
    # 关键词按词频排序，附带次数
    kw_pairs = sorted([(str(k), int(v)) for k, v in counts.items() if v], key=lambda kv: (-kv[1], kv[0]))
    top = [k for k, _ in kw_pairs[:4]]
    label = str(interval.get("label") or "").strip()

    core_start = float(interval.get("core_start_sec", interval.get("start_sec", 0)) or 0)
    core_end = float(interval.get("core_end_sec", interval.get("end_sec", 0)) or 0)
    subs_in = _clip_subtitles(subtitles, core_start, core_end) or _clip_subtitles(
        subtitles, float(interval.get("start_sec", 0) or 0), float(interval.get("end_sec", 0) or 0)
    )
    # 优先用词频前 3 作为摘要关键词，避免泛关键词稀释
    summary = _extract_summary(subs_in, top[:3])
    if not summary:
        summary = clean_utterance(str(interval.get("subtitle_summary") or ""))
        summary = truncate_text(summary, 180)
    src = str(interval.get("source") or interval.get("type") or "visual")

    if kw_pairs:
        kw_txt = " / ".join(top[:3])
        if src == "subtitle_suspect":
            topic_title = f"{kw_txt} · 白底源码 / 实操"
        else:
            topic_title = f"{kw_txt} · 终端 / IDE 实操"
    else:
        # 无关键词命中的视觉片段：用摘要首句/标签概括，退化为通用标题
        phrase = clean_utterance(summary or label)
        if phrase and phrase.lower() != "demo" and len(re.sub(r"\W", "", phrase)) >= 4:
            topic_title = truncate_text(phrase, 26).rstrip("，。,.、；;") + " · 现场演示"
        else:
            topic_title = "终端 / 系统实操演示"
    if not summary:
        summary = "该片段未匹配到清晰的字幕要点，建议直接播放画面确认（并参考上方主题关键词）。"
    return {
        "topic_title": topic_title,
        "topic_summary": summary,
        "keywords": kw_pairs[:6],
        "subtitle_excerpt": truncate_text(clean_utterance(str(interval.get("subtitle_summary") or "")), 150),
    }


# ---------------------------------------------------------------------------
# 缺失元数据补全
# ---------------------------------------------------------------------------

def enrich_lesson_times(manifest: dict, manifest_path: Path, client: Optional[ApiClient] = None) -> int:
    """为已生成回放的课次补全 begin_time（回放开始 Unix 时间戳）等时间字段，并写回 manifest。"""
    needs = []
    for lesson in manifest.get("lessons") or []:
        if (lesson.get("status") or "ok") != "ok":
            continue
        if not lesson.get("begin_time") or float(lesson.get("begin_time") or 0) <= 0:
            needs.append(lesson)
    if not needs or client is None:
        return 0
    updated = 0
    for lesson in needs:
        sub_id = str(lesson.get("sub_id") or "")
        course_id = str(lesson.get("course_id") or manifest.get("course_id") or "")
        try:
            info = client.get_fresh_stream_url(sub_id, course_id)
            lesson["begin_time"] = float(info.begin_time or 0.0)
            lesson["end_at"] = float(info.end_at or 0.0)
            updated += 1
            logger.info("补全课次时间基准: sub_id=%s begin_time=%s（%s）", sub_id, lesson["begin_time"], epoch_datetime(lesson["begin_time"]))
        except ZjuError as exc:
            logger.warning("补全 sub_id=%s 的 begin_time 失败，将回退到课表开始时间: %s", sub_id, exc)
    if updated:
        save_json_atomic(manifest_path, manifest)
    return updated


# ---------------------------------------------------------------------------
# HTML 页面
# ---------------------------------------------------------------------------

def _esc(v: Any) -> str:
    return html.escape(str(v if v is not None else ""), quote=True)


def collect_site_clips(manifest: dict, output_dir: Path, cache_dir: Optional[Path]) -> tuple[list[dict], list[dict]]:
    """整理可直接打包的片段（clip_status=done 且文件存在），返回 (clips, missing)。"""
    clips: list[dict] = []
    missing: list[dict] = []
    subs_cache: dict[str, list[dict]] = {}
    for lesson in manifest.get("lessons") or []:
        sub_id = str(lesson.get("sub_id") or "")
        course_id = str(lesson.get("course_id") or manifest.get("course_id") or "")
        lesson_date = str(lesson.get("date") or "")
        period = str(lesson.get("period") or "")
        lecturer = str(lesson.get("lecturer") or " / ".join(lesson.get("teachers") or []))
        begin_time = float(lesson.get("begin_time") or 0.0)
        fallback_anchor = float(lesson.get("start_at") or 0.0)
        anchor = begin_time if begin_time > 1_000_000_000 else fallback_anchor
        time_estimated = not (begin_time > 1_000_000_000)
        if sub_id not in subs_cache:
            subs_cache[sub_id] = _load_subtitle_cache(cache_dir, sub_id)
        subtitles = subs_cache[sub_id]

        for it in lesson.get("intervals") or []:
            clip_rel = str(it.get("clip_relpath") or "").replace("\\", "/")
            clip_src = output_dir / clip_rel if clip_rel else None
            thumb_rel = str(it.get("thumb_relpath") or "").replace("\\", "/")
            thumb_src = output_dir / thumb_rel if thumb_rel else None
            status = str(it.get("clip_status") or "pending")
            base_record = {"sub_id": sub_id, "lesson_index": lesson.get("index"), "index": it.get("index"), "clip_relpath": clip_rel, "status": status}
            if status != "done" or clip_src is None or not clip_src.exists() or clip_src.stat().st_size <= 102400:
                missing.append(base_record)
                continue
            idx = int(it.get("index") or 0)
            video_arc = f"videos/{sub_id}/{idx:02d}.mp4"
            thumb_arc = thumb_rel if (thumb_src is not None and thumb_src.exists()) else ""
            source = str(it.get("source") or it.get("type") or "visual")
            topic = build_topic(it, subtitles)
            override = TOPIC_OVERRIDES.get((sub_id, idx))
            if override:
                if override.get("title"):
                    topic["topic_title"] = override["title"]
                if override.get("summary"):
                    topic["topic_summary"] = override["summary"]
                if "excerpt" in override:
                    topic["subtitle_excerpt"] = str(override.get("excerpt") or "")
            start_sec = float(it.get("start_sec") or 0.0)
            end_sec = float(it.get("end_sec") or 0.0)
            dur_sec = float(it.get("duration_sec") or max(0.0, end_sec - start_sec))
            clock_start = epoch_clock(anchor + start_sec) if anchor else "—"
            clock_end = epoch_clock(anchor + end_sec) if anchor else "—"
            clip_date = epoch_datetime(anchor + start_sec)[:10] if anchor else lesson_date
            date_disp = date_with_weekday(clip_date or lesson_date)
            rec = {
                "sub_id": sub_id,
                "lesson_index": lesson.get("index"),
                "index": idx,
                "source": source,
                "recommended": source != "subtitle_suspect",
                "lesson_date": lesson_date,
                "date_display": date_disp,
                "period": period,
                "lecturer": lecturer,
                "start_sec": start_sec,
                "end_sec": end_sec,
                "duration_sec": dur_sec,
                "clock_start": clock_start,
                "clock_end": clock_end,
                "time_estimated": time_estimated,
                "video_range": f"{fmt_video_clock(start_sec)} – {fmt_video_clock(end_sec)}",
                "duration_fmt": fmt_video_clock(dur_sec),
                "video_arc": video_arc,
                "online_asset": online_asset_name(sub_id, idx),
                "thumb_arc": thumb_arc,
                "clip_src_path": str(clip_src),
                "thumb_src_path": str(thumb_src) if thumb_arc else "",
                "clip_size_bytes": clip_src.stat().st_size,
                "label": str(it.get("label") or "demo"),
                "kind_label": SOURCE_BADGE.get(source, source),
                "topic_title": topic["topic_title"],
                "topic_summary": topic["topic_summary"],
                "keywords": topic["keywords"],
                "subtitle_excerpt": topic["subtitle_excerpt"],
                "title": str(lesson.get("title") or ""),
                "begin_time": begin_time,
                "time_anchor": anchor,
            }
            rec["search_text"] = " ".join([
                str(rec["lesson_index"]), str(rec["index"]), sub_id, rec["lesson_date"], rec["period"], rec["lecturer"],
                rec["topic_title"], rec["topic_summary"], rec["label"], " ".join(k for k, _ in rec["keywords"]),
                rec["source"], rec["kind_label"], rec["title"],
            ]).lower()
            clips.append(rec)
    clips.sort(key=lambda c: (int(c["lesson_index"] or 0), int(c["index"] or 0)))
    return clips, missing


def _render_html_legacy(manifest: dict, clips: list[dict]) -> str:
    """旧版页面渲染（保留供参考；当前使用 site_renderer.render_html）。"""
    course_name = str(manifest.get("course_name") or "课程")
    course_id = str(manifest.get("course_id") or "")
    generated = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    total = len(clips)
    rec_count = sum(1 for c in clips if c["recommended"])
    sus_count = total - rec_count
    rec_dur = sum(c["duration_sec"] for c in clips if c["recommended"])
    all_dur = sum(c["duration_sec"] for c in clips)
    lessons_with_clips = []
    seen_subs = set()
    for c in clips:
        if c["sub_id"] not in seen_subs:
            seen_subs.add(c["sub_id"])
            lessons_with_clips.append(c["sub_id"])
    scanned_ok = sum(1 for l in manifest.get("lessons") or [] if (l.get("status") or "ok") == "ok")
    catalogue_n = manifest.get("catalogue_lesson_count") or len(manifest.get("lessons") or [])
    total_size_gb = sum(c["clip_size_bytes"] for c in clips) / (1024 ** 3)

    # 按课次分组
    groups: list[tuple[dict, list[dict]]] = []
    by_sub: dict[str, list[dict]] = {}
    for c in clips:
        by_sub.setdefault(c["sub_id"], []).append(c)
    lesson_meta = {str(l.get("sub_id")): l for l in manifest.get("lessons") or []}
    for sub_id, items in by_sub.items():
        groups.append((lesson_meta.get(sub_id, {}), items))

    # 过滤重复缩略图，收集需要复制的文件
    option_html = ['<option value="">全部课次</option>']
    for lm, items in groups:
        sub_id = str(lm.get("sub_id") or items[0]["sub_id"])
        idx = lm.get("index") or items[0]["lesson_index"]
        date = items[0]["lesson_date"]
        period = items[0]["period"]
        rec_n = sum(1 for x in items if x["recommended"])
        sus_n = len(items) - rec_n
        extra = f"推荐 {rec_n}" + (f" / 待复核 {sus_n}" if sus_n else "")
        option_html.append(f'<option value="{_esc(sub_id)}">第 {_esc(idx)} 讲 · {_esc(date)} {_esc(period)}（{extra}）</option>')

    blocks_html: list[str] = []
    for lm, items in groups:
        sub_id = str(lm.get("sub_id") or items[0]["sub_id"])
        idx = lm.get("index") or items[0]["lesson_index"]
        first = items[0]
        rec_n = sum(1 for x in items if x["recommended"])
        sus_n = len(items) - rec_n
        teacher = _esc(first["lecturer"] or "—")
        dur_lesson = float(lm.get("duration_sec") or 0)
        chips = [f'<span class="pill pill-blue">{rec_n} 个推荐</span>']
        if sus_n:
            chips.append(f'<span class="pill pill-amber">{sus_n} 个白底兜底</span>')
        blocks_html.append(
            f'<section class="lesson-block" data-lesson="{_esc(sub_id)}">\n'
            f'  <div class="lesson-head">\n'
            f'    <div class="lesson-title"><span class="lesson-no">第 {_esc(idx)} 讲</span>'
            f'<h2>{_esc(first["date_display"])} · {_esc(first["period"])}</h2></div>\n'
            f'    <div class="lesson-meta"><span>主讲：{teacher}</span><span>课堂回放时长：{_esc(fmt_video_clock(dur_lesson))}</span>'
            f'<span>sub_id：{_esc(sub_id)}</span>{"".join(chips)}</div>\n'
            f'  </div>\n  <div class="grid">\n'
        )
        for c in items:
            kind_cls = "badge-suspect" if not c["recommended"] else "badge-rec"
            kw_chips = "".join(f'<span class="kw">{_esc(k)}<em>×{_esc(v)}</em></span>' for k, v in c["keywords"])
            if not kw_chips:
                kw_chips = '<span class="kw kw-muted">字幕未命中关键词</span>'
            poster_attr = f' poster="{_esc(c["thumb_arc"])}"' if c["thumb_arc"] else ""
            time_note = "（按课表开始时间估算）" if c["time_estimated"] else ""
            excerpt_html = ""
            if c["subtitle_excerpt"] and c["subtitle_excerpt"] not in c["topic_summary"]:
                excerpt_html = f'<p class="excerpt"><span>字幕节选</span>{_esc(c["subtitle_excerpt"])}</p>'
            rec_attr = "1" if c["recommended"] else "0"
            blocks_html.append(
                f'    <article class="card" data-lesson="{_esc(sub_id)}" data-recommended="{rec_attr}" data-source="{_esc(c["source"])}" data-search="{_esc(c["search_text"])}">\n'
                f'      <div class="video-wrap">\n'
                f'        <video controls preload="none" playsinline{poster_attr}>\n'
                f'          <source src="{_esc(c["video_arc"])}" type="video/mp4">\n'
                f'          你的浏览器不支持 HTML5 视频，请直接打开 <a href="{_esc(c["video_arc"])}">{_esc(c["video_arc"])}</a>\n'
                f'        </video>\n'
                f'        <span class="badge {kind_cls}">{_esc(c["kind_label"])}</span>\n'
                f'        <span class="badge badge-time">{_esc(c["duration_fmt"])}</span>\n'
                f'      </div>\n'
                f'      <div class="card-body">\n'
                f'        <div class="card-top"><span class="clip-no">片段 {int(c["index"]):02d}</span><span class="source-tag">{_esc(c["source"])}</span></div>\n'
                f'        <h3>{_esc(c["topic_title"])}</h3>\n'
                f'        <p class="topic"><span class="topic-label">主题概括</span>{_esc(c["topic_summary"])}</p>\n'
                f'        <div class="meta-grid">\n'
                f'          <div><span class="m-label">上课时间</span><span class="m-val">{_esc(c["date_display"])} · {_esc(c["period"])}</span></div>\n'
                f'          <div><span class="m-label">具体时间点{time_note}</span><span class="m-val"><strong>{_esc(c["clock_start"])} – {_esc(c["clock_end"])}</strong></span></div>\n'
                f'          <div><span class="m-label">视频内位置</span><span class="m-val">{_esc(c["video_range"])}（时长 {_esc(c["duration_fmt"])}）</span></div>\n'
                f'          <div><span class="m-label">主讲 / 课次</span><span class="m-val">{teacher} · 第 {_esc(c["lesson_index"])} 讲</span></div>\n'
                f'        </div>\n'
                f'        <div class="kw-row">{kw_chips}</div>\n'
                f'{excerpt_html}\n'
                f'        <div class="card-foot"><a class="open-link" href="{_esc(c["video_arc"])}" target="_blank" rel="noopener">单独打开 MP4</a><a class="dl-link" href="{_esc(c["video_arc"])}" download>下载此片段</a></div>\n'
                f'      </div>\n'
                f'    </article>\n'
            )
        blocks_html.append("  </div>\n</section>")

    notice_extra = ""
    if any(c["time_estimated"] for c in clips):
        notice_extra = "部分课次缺少回放开始时间基准，具体时间点按课表开始时间估算。"

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(course_name)} · 智云课堂 Demo 合集</title>
<style>
:root {{
  --blue: #0b4f9c; --blue-dark: #07366e; --ink: #182233; --muted: #627086;
  --bg: #eef2f8; --card: #ffffff; --line: #dde5f0; --teal: #0e8f7e; --amber: #b26500;
  --radius: 16px; --shadow: 0 10px 28px rgba(18, 44, 82, .10);
}}
* {{ box-sizing: border-box; }}
html {{ scroll-behavior: smooth; }}
body {{ margin: 0; background: var(--bg); color: var(--ink); font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif; line-height: 1.6; }}
a {{ color: var(--blue); }}
.hero {{ background: radial-gradient(1200px 500px at 85% -10%, #2b7bd4 0%, transparent 60%), linear-gradient(135deg, #06316a 0%, #0b4f9c 55%, #0c6b83 100%); color: #fff; padding: 34px 28px 30px; }}
.hero-inner {{ max-width: 1320px; margin: 0 auto; }}
.hero .eyebrow {{ display: inline-block; font-size: 13px; letter-spacing: .14em; text-transform: uppercase; opacity: .82; background: rgba(255,255,255,.12); padding: 4px 12px; border-radius: 999px; }}
.hero h1 {{ margin: 12px 0 8px; font-size: clamp(26px, 3.6vw, 42px); line-height: 1.25; font-weight: 800; letter-spacing: .01em; }}
.hero p.sub {{ margin: 0 0 20px; opacity: .9; max-width: 900px; font-size: 15px; }}
.stats {{ display: flex; flex-wrap: wrap; gap: 12px; margin-top: 16px; }}
.stat {{ background: rgba(255,255,255,.11); border: 1px solid rgba(255,255,255,.18); border-radius: 12px; padding: 10px 16px; min-width: 130px; }}
.stat b {{ display: block; font-size: 22px; line-height: 1.25; font-variant-numeric: tabular-nums; }}
.stat span {{ font-size: 12px; opacity: .82; }}
.notice {{ max-width: 1320px; margin: 18px auto 0; padding: 0 28px; }}
.notice-box {{ background: #fff9e8; border: 1px solid #f0d794; color: #5b4308; border-radius: 12px; padding: 12px 16px; font-size: 13.5px; }}
.notice-box b {{ color: #7a5200; }}
.toolbar {{ position: sticky; top: 0; z-index: 30; background: rgba(255,255,255,.94); backdrop-filter: blur(10px); border-bottom: 1px solid var(--line); box-shadow: 0 4px 18px rgba(15, 38, 73, .06); }}
.toolbar-inner {{ max-width: 1320px; margin: 0 auto; padding: 12px 28px; display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }}
.tabs {{ display: flex; gap: 6px; background: #eaf0f8; border-radius: 12px; padding: 4px; }}
.tab {{ border: 0; background: transparent; color: #36465d; font: inherit; font-size: 14px; font-weight: 650; padding: 7px 14px; border-radius: 9px; cursor: pointer; white-space: nowrap; }}
.tab small {{ font-weight: 500; opacity: .7; margin-left: 4px; }}
.tab.active {{ background: #fff; color: var(--blue); box-shadow: 0 2px 8px rgba(16, 45, 88, .13); }}
.tab[data-filter="suspect"].active {{ color: var(--amber); }}
.search-wrap {{ flex: 1 1 230px; min-width: 210px; position: relative; }}
.search-wrap input {{ width: 100%; border: 1px solid var(--line); background: #f8fafd; border-radius: 11px; padding: 9px 13px 9px 36px; font: inherit; font-size: 14px; color: var(--ink); outline: none; }}
.search-wrap input:focus {{ border-color: #88b4e8; box-shadow: 0 0 0 3px rgba(11, 79, 156, .10); background: #fff; }}
.search-wrap::before {{ content: "⌕"; position: absolute; left: 12px; top: 50%; transform: translateY(-52%); font-size: 18px; color: #7d8ca2; }}
select#lessonSelect {{ border: 1px solid var(--line); background: #f8fafd; border-radius: 11px; padding: 9px 12px; font: inherit; font-size: 14px; color: var(--ink); max-width: 330px; outline: none; }}
.result-info {{ font-size: 13px; color: var(--muted); white-space: nowrap; }}
main {{ max-width: 1320px; margin: 0 auto; padding: 24px 28px 56px; }}
.lesson-block {{ margin: 0 0 34px; scroll-margin-top: 86px; }}
.lesson-head {{ display: flex; flex-wrap: wrap; justify-content: space-between; gap: 10px 18px; align-items: flex-end; padding: 2px 2px 12px; border-bottom: 2px solid #d7e2f0; margin-bottom: 16px; }}
.lesson-title {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }}
.lesson-no {{ background: var(--blue); color: #fff; border-radius: 9px; padding: 4px 10px; font-size: 13px; font-weight: 700; letter-spacing: .02em; }}
.lesson-head h2 {{ margin: 0; font-size: 20px; line-height: 1.35; }}
.lesson-meta {{ display: flex; flex-wrap: wrap; gap: 8px 12px; align-items: center; color: var(--muted); font-size: 13px; }}
.pill {{ border-radius: 999px; padding: 2px 10px; font-size: 12px; font-weight: 650; }}
.pill-blue {{ background: #e5f0fd; color: #0b4f9c; }}
.pill-amber {{ background: #fff1d6; color: #925400; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(360px, 1fr)); gap: 18px; }}
.card {{ background: var(--card); border: 1px solid var(--line); border-radius: var(--radius); overflow: hidden; box-shadow: var(--shadow); display: flex; flex-direction: column; min-width: 0; transition: transform .16s ease, box-shadow .16s ease; }}
.card:hover {{ transform: translateY(-2px); box-shadow: 0 16px 34px rgba(18, 44, 82, .14); }}
.video-wrap {{ position: relative; background: #07111f; aspect-ratio: 16 / 9; }}
.video-wrap video {{ display: block; width: 100%; height: 100%; object-fit: contain; background: #000; }}
.badge {{ position: absolute; top: 10px; border-radius: 999px; padding: 4px 10px; font-size: 12px; font-weight: 700; line-height: 1.4; backdrop-filter: blur(6px); }}
.badge-rec {{ left: 10px; background: rgba(8, 104, 91, .90); color: #fff; }}
.badge-suspect {{ left: 10px; background: rgba(178, 101, 0, .93); color: #fff; }}
.badge-time {{ right: 10px; background: rgba(4, 12, 24, .78); color: #fff; font-variant-numeric: tabular-nums; }}
.card-body {{ padding: 15px 16px 14px; display: flex; flex-direction: column; gap: 9px; flex: 1; }}
.card-top {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; }}
.clip-no {{ font-size: 12px; font-weight: 750; color: var(--blue); letter-spacing: .04em; }}
.source-tag {{ font-size: 11.5px; color: #60728b; background: #f0f4fa; border-radius: 6px; padding: 2px 7px; font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }}
.card[data-source="subtitle_suspect"] .clip-no {{ color: var(--amber); }}
.card[data-source="subtitle_suspect"] .source-tag {{ background: #fff2da; color: #8a5100; }}
.card h3 {{ margin: 0; font-size: 17px; line-height: 1.4; color: #10233d; }}
.topic {{ margin: 0; font-size: 13.5px; color: #36465d; background: #f6f9fd; border-left: 3px solid #8fb6e5; border-radius: 0 8px 8px 0; padding: 8px 11px; }}
.card[data-source="subtitle_suspect"] .topic {{ background: #fffaf0; border-left-color: #e7b45c; }}
.topic-label {{ display: inline-block; font-weight: 750; color: var(--blue); margin-right: 6px; }}
.card[data-source="subtitle_suspect"] .topic-label {{ color: #996000; }}
.meta-grid {{ display: grid; gap: 5px; font-size: 13px; }}
.meta-grid > div {{ display: flex; gap: 8px; align-items: baseline; }}
.m-label {{ flex: 0 0 92px; color: #7b899d; font-size: 12px; }}
.m-val {{ color: #24364f; min-width: 0; }}
.m-val strong {{ font-variant-numeric: tabular-nums; font-size: 14px; color: #0b3d79; letter-spacing: .01em; }}
.kw-row {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.kw {{ display: inline-flex; align-items: center; gap: 3px; background: #edf5ff; color: #0c4c99; border-radius: 7px; padding: 2px 8px; font-size: 12px; font-weight: 650; }}
.kw em {{ font-style: normal; opacity: .62; font-weight: 500; }}
.kw-muted {{ background: #f1f3f6; color: #76859a; font-weight: 500; }}
.excerpt {{ margin: 0; font-size: 12.5px; color: #647287; border-top: 1px dashed #dce5f0; padding-top: 8px; }}
.excerpt span {{ font-weight: 700; color: #526277; margin-right: 5px; }}
.card-foot {{ margin-top: auto; padding-top: 10px; border-top: 1px solid #edf1f7; display: flex; align-items: center; justify-content: space-between; gap: 10px; font-size: 13px; }}
.open-link {{ font-weight: 650; text-decoration: none; }}
.open-link:hover {{ text-decoration: underline; }}
.dl-link {{ color: #4b5e78; background: #eff3f9; border-radius: 8px; padding: 5px 11px; text-decoration: none; font-weight: 600; }}
.dl-link:hover {{ background: #e2ebf7; color: #0b4f9c; }}
.empty {{ text-align: center; color: var(--muted); padding: 60px 20px; font-size: 15px; }}
footer {{ max-width: 1320px; margin: 0 auto; padding: 18px 28px 40px; color: #7b899d; font-size: 12.5px; border-top: 1px solid #dbe4f0; }}
@media (max-width: 720px) {{
  .hero {{ padding: 26px 18px 24px; }}
  .toolbar-inner, .notice, main, footer {{ padding-left: 16px; padding-right: 16px; }}
  .grid {{ grid-template-columns: 1fr; }}
  .m-label {{ flex-basis: 86px; }}
  select#lessonSelect {{ max-width: 100%; width: 100%; }}
  .result-info {{ width: 100%; }}
}}
</style>
</head>
<body>
<header class="hero">
  <div class="hero-inner">
    <span class="eyebrow">ZJU · 智云课堂 · Demo 复习合集</span>
    <h1>{_esc(course_name)} · 课堂 Demo 片段合集</h1>
    <p class="sub">整学期 {_esc(catalogue_n)} 节次安排（{_esc(scanned_ok)} 节已生成回放）的自动检测与远程无损切片。共收录 <b>{total}</b> 个片段：推荐 Demo <b>{rec_count}</b> 个 + 白底实操兜底 <b>{sus_count}</b> 个，全部 MP4 可直接离线播放。</p>
    <div class="stats">
      <div class="stat"><b>{rec_count}</b><span>推荐 Demo（终端 / IDE）</span></div>
      <div class="stat"><b>{sus_count}</b><span>白底实操兜底（待复核）</span></div>
      <div class="stat"><b>{fmt_hm(rec_dur)}</b><span>推荐片段总时长</span></div>
      <div class="stat"><b>{fmt_hm(all_dur)}</b><span>全部片段总时长</span></div>
      <div class="stat"><b>{total_size_gb:.2f} GB</b><span>视频总大小（原始录制码流）</span></div>
      <div class="stat"><b>{_esc(len(lessons_with_clips))}</b><span>含 Demo 的课次</span></div>
    </div>
  </div>
</header>
<div class="notice">
  <div class="notice-box">
    <b>观看与判读说明：</b>① 时间基准：按每节课回放录像开始时间（<code>begin_time</code>）换算“具体时间点”，与教室钟表可能相差约 1 分钟内；视频内位置即片段在回放中的 MM:SS。② 推荐 Demo 由“暗色像素 + 边缘/工作区过滤 + 字幕关键词校准”检出；白底实操兜底为连续 60 秒字幕命中 ≥3 次的候选，含少量理论课浅色 PPT 误报，已用橙色标记，默认在“白底兜底”标签或“全部”中展示。③ 视频为智云课堂教室录播流（教师 + 投影画面）的远程无损切片。{_esc(notice_extra)}
  </div>
</div>
<div class="toolbar">
  <div class="toolbar-inner">
    <div class="tabs" role="tablist" aria-label="片段类型筛选">
      <button class="tab active" data-filter="recommended" type="button">推荐 Demo<small>{rec_count}</small></button>
      <button class="tab" data-filter="suspect" type="button">白底兜底<small>{sus_count}</small></button>
      <button class="tab" data-filter="all" type="button">全部<small>{total}</small></button>
    </div>
    <div class="search-wrap"><input id="search" type="search" placeholder="搜索主题、关键词、日期、主讲…（按 / 聚焦）" autocomplete="off"></div>
    <select id="lessonSelect" aria-label="按课次筛选">{''.join(option_html)}</select>
    <span class="result-info" id="resultInfo">显示 {total} / {total} 个片段</span>
  </div>
</div>
<main>
  <div id="empty" class="empty" hidden>没有符合当前筛选条件的片段，试试切换标签或清空搜索关键词。</div>
  {''.join(blocks_html)}
</main>
<footer>
  由 zju-demo-extractor 自动生成于 {_esc(generated)} · 课程 {_esc(course_name)}（course_id {_esc(course_id)}）· 仅供个人复习使用，请勿二次传播。
  本页面完全离线运行，不依赖任何外部字体、脚本或网络资源。
</footer>
<script>
(function () {{
  var state = {{ filter: 'recommended', lesson: '', query: '' }};
  var tabs = Array.prototype.slice.call(document.querySelectorAll('.tab'));
  var cards = Array.prototype.slice.call(document.querySelectorAll('.card'));
  var blocks = Array.prototype.slice.call(document.querySelectorAll('.lesson-block'));
  var search = document.getElementById('search');
  var lessonSelect = document.getElementById('lessonSelect');
  var info = document.getElementById('resultInfo');
  var empty = document.getElementById('empty');
  var total = cards.length;
  function apply() {{
    var shown = 0;
    cards.forEach(function (card) {{
      var rec = card.getAttribute('data-recommended') === '1';
      var okFilter = state.filter === 'all' || (state.filter === 'recommended' && rec) || (state.filter === 'suspect' && !rec);
      var okLesson = !state.lesson || card.getAttribute('data-lesson') === state.lesson;
      var okQuery = !state.query || (card.getAttribute('data-search') || '').indexOf(state.query) !== -1;
      var visible = okFilter && okLesson && okQuery;
      card.style.display = visible ? '' : 'none';
      if (visible) shown++;
      var v = card.querySelector('video');
      if (v && !visible && !v.paused) {{ v.pause(); }}
    }});
    blocks.forEach(function (block) {{
      var any = Array.prototype.slice.call(block.querySelectorAll('.card')).some(function (c) {{ return c.style.display !== 'none'; }});
      block.style.display = any ? '' : 'none';
    }});
    info.textContent = '显示 ' + shown + ' / ' + total + ' 个片段';
    empty.hidden = shown !== 0;
  }}
  tabs.forEach(function (tab) {{
    tab.addEventListener('click', function () {{
      tabs.forEach(function (t) {{ t.classList.remove('active'); }});
      tab.classList.add('active');
      state.filter = tab.getAttribute('data-filter');
      apply();
    }});
  }});
  search.addEventListener('input', function () {{
    state.query = search.value.trim().toLowerCase();
    apply();
  }});
  lessonSelect.addEventListener('change', function () {{
    state.lesson = lessonSelect.value;
    apply();
  }});
  document.addEventListener('keydown', function (e) {{
    if (e.key === '/' && document.activeElement !== search) {{
      e.preventDefault(); search.focus();
    }}
    if (e.key === 'Escape' && document.activeElement === search) {{
      if (search.value) {{ search.value = ''; state.query = ''; apply(); }} else {{ search.blur(); }}
    }}
  }});
  apply();
}})();
</script>
</body>
</html>
"""
    return html_doc


# ---------------------------------------------------------------------------
# 打包
# ---------------------------------------------------------------------------

def _link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        try:
            dst.unlink()
        except Exception:
            pass
    try:
        os.link(src, dst)  # 同卷硬链接：不额外占用空间，打包读取无影响
    except Exception:
        shutil.copy2(src, dst)


def build_package(
    manifest_path: str | os.PathLike,
    *,
    output_dir: Optional[Path] = None,
    cache_dir: Optional[Path] = None,
    site_dir: Optional[Path] = None,
    zip_path: Optional[Path] = None,
    allow_missing: bool = False,
    online_base_url: str = "",
) -> dict:
    """生成 HTML 站点目录并打成 zip（zip 内仅 index.html / videos / thumbs，不含源码）。

    output_dir 默认取 manifest 所在目录；site_dir 默认为 output_dir/<course_name>_Demo合集；
    zip_path 默认为 output_dir/<course_name>_Demo合集.zip。
    """
    mp = Path(manifest_path).expanduser().resolve()
    if not mp.exists():
        raise FileNotFoundError(f"manifest 不存在: {mp}")
    with open(mp, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    out_dir = Path(output_dir).expanduser().resolve() if output_dir else mp.parent
    course_name = str(manifest.get("course_name") or "课程")
    safe_course = sanitize_path_component(course_name, fallback="course")
    stage = Path(site_dir).expanduser().resolve() if site_dir else (out_dir / f"{safe_course}_Demo合集")
    zip_file = Path(zip_path).expanduser().resolve() if zip_path else (out_dir / f"{safe_course}_Demo合集.zip")

    clips, missing = collect_site_clips(manifest, out_dir, cache_dir)
    if missing and not allow_missing:
        preview = "; ".join(f"{m.get('sub_id')}_{m.get('index')}({m.get('status')})" for m in missing[:12])
        raise RuntimeError(f"仍有 {len(missing)} 个片段未切片/文件缺失，无法打包（示例：{preview}）。请先执行 slice --include-suspect，或加 --allow-missing 忽略。")
    if not clips:
        raise RuntimeError("manifest 中没有可打包的已切片片段")

    # 重新生成 staging 目录
    if stage.exists():
        shutil.rmtree(stage)
    (stage / "videos").mkdir(parents=True, exist_ok=True)
    (stage / "thumbs").mkdir(parents=True, exist_ok=True)

    copied_videos = 0
    copied_thumbs = 0
    seen_thumbs = set()
    logger.info("生成 HTML 合集目录: %s（%d 个片段）", stage, len(clips))
    for i, c in enumerate(clips, 1):
        src = Path(c["clip_src_path"])
        arc = Path(c["video_arc"])
        dst = stage / arc
        _link_or_copy(src, dst)
        copied_videos += 1
        if c["thumb_arc"] and c["thumb_arc"] not in seen_thumbs:
            seen_thumbs.add(c["thumb_arc"])
            ts = Path(c["thumb_src_path"])
            if ts.exists():
                tdst = stage / Path(c["thumb_arc"])
                tdst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ts, tdst)
                copied_thumbs += 1
        if i % 20 == 0 or i == len(clips):
            logger.info("  已准备 %d/%d 个片段文件", i, len(clips))

    html_text = render_site_html(manifest, clips, online_base_url=online_base_url)
    (stage / "index.html").write_text(html_text, encoding="utf-8")
    logger.info("已写入页面: %s（%.1f KB）", stage / "index.html", len(html_text.encode("utf-8")) / 1024)

    # zip 打包（mp4/jpg 已压缩 -> ZIP_STORED 最快；html 单独 deflate）
    zip_file.parent.mkdir(parents=True, exist_ok=True)
    if zip_file.exists():
        zip_file.unlink()
    top_folder = stage.name
    files_to_zip: list[Path] = [stage / "index.html"]
    files_to_zip += sorted((stage / "thumbs").rglob("*"))
    files_to_zip += sorted((stage / "videos").rglob("*"))
    files_to_zip = [p for p in files_to_zip if p.is_file()]
    total_bytes = sum(p.stat().st_size for p in files_to_zip)
    logger.info("开始打包 zip: %s（%d 个文件，%.2f GB，这可能需要几分钟）", zip_file, len(files_to_zip), total_bytes / (1024 ** 3))
    written = 0
    last_log = 0.0
    import time as _time
    with zipfile.ZipFile(zip_file, "w", allowZip64=True) as zf:
        for p in files_to_zip:
            rel = p.relative_to(stage).as_posix()
            arcname = f"{top_folder}/{rel}"
            if p.suffix.lower() == ".html":
                zf.write(p, arcname, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
            else:
                zf.write(p, arcname, compress_type=zipfile.ZIP_STORED)
            written += p.stat().st_size
            now = _time.time()
            if now - last_log >= 5 or p == files_to_zip[-1]:
                last_log = now
                logger.info("  打包进度 %.1f%%（%.2f / %.2f GB）", written * 100.0 / max(1, total_bytes), written / (1024 ** 3), total_bytes / (1024 ** 3))
    logger.info("zip 打包完成: %s（%.2f GB）", zip_file, zip_file.stat().st_size / (1024 ** 3))
    return {
        "zip_path": str(zip_file),
        "site_dir": str(stage),
        "html_path": str(stage / "index.html"),
        "course_name": course_name,
        "clip_count": len(clips),
        "recommended_count": sum(1 for c in clips if c["recommended"]),
        "suspect_count": sum(1 for c in clips if not c["recommended"]),
        "videos_copied": copied_videos,
        "thumbs_copied": copied_thumbs,
        "zip_size_bytes": zip_file.stat().st_size,
        "missing": missing,
    }


def build_pages_dir(
    manifest_path: str | os.PathLike,
    *,
    docs_dir: Path,
    output_dir: Optional[Path] = None,
    cache_dir: Optional[Path] = None,
    online_base_url: str,
    allow_missing: bool = False,
) -> dict:
    """生成 GitHub Pages 用的轻量目录：index.html + thumbs + .nojekyll（不含 MP4）。

    页面在 *.github.io 域名下会自动把视频源切换为 `online_base_url + v_<sub_id>_<idx>.mp4`
    （Release 资源），本地解压 zip 的同一份 HTML 则继续使用相对路径 videos/。
    """
    if not online_base_url:
        raise ValueError("build_pages_dir 需要 online_base_url")
    mp = Path(manifest_path).expanduser().resolve()
    with open(mp, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    out_dir = Path(output_dir).expanduser().resolve() if output_dir else mp.parent
    docs = Path(docs_dir).expanduser().resolve()
    clips, missing = collect_site_clips(manifest, out_dir, cache_dir)
    if missing and not allow_missing:
        preview = "; ".join(f"{m.get('sub_id')}_{m.get('index')}({m.get('status')})" for m in missing[:12])
        raise RuntimeError(f"仍有 {len(missing)} 个片段未切片/缺失，无法生成在线页面（示例：{preview}）")
    if docs.exists():
        shutil.rmtree(docs)
    (docs / "thumbs").mkdir(parents=True, exist_ok=True)
    copied_thumbs = 0
    seen = set()
    for c in clips:
        rel = c.get("thumb_arc") or ""
        if not rel or rel in seen:
            continue
        seen.add(rel)
        src = Path(c["thumb_src_path"])
        if src.exists() and (out_dir / rel).exists():
            dst = docs / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied_thumbs += 1
    html_text = render_site_html(manifest, clips, online_base_url=online_base_url, prefer_online_source=True)
    (docs / "index.html").write_text(html_text, encoding="utf-8")
    (docs / ".nojekyll").write_text("", encoding="utf-8")
    logger.info("已生成 GitHub Pages 轻量目录: %s（index.html %.1f KB，%d 张缩略图，在线视频前缀 %s）",
                docs, len(html_text.encode("utf-8")) / 1024, copied_thumbs, online_base_url)
    return {
        "docs_dir": str(docs),
        "html_path": str(docs / "index.html"),
        "thumb_count": copied_thumbs,
        "clip_count": len(clips),
        "online_base_url": online_base_url.rstrip("/") + "/",
    }
