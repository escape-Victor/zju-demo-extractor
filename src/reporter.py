"""生成人工抽检与 Obsidian 友好的 Markdown 索引，并维护 manifest.json。"""

from __future__ import annotations

import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any, Optional

from .api_client import save_json_atomic

logger = logging.getLogger(__name__)

SOURCE_LABELS = {
    "visual": "visual",
    "visual+subtitle": "visual+subtitle",
    "subtitle_suspect": "subtitle_suspect",
}


def fmt_mmss(sec: Any) -> str:
    try:
        s = max(0, int(round(float(sec))))
    except (TypeError, ValueError):
        s = 0
    return f"{s // 60:02d}:{s % 60:02d}"


def fmt_duration(sec: Any) -> str:
    try:
        s = max(0, int(round(float(sec))))
    except (TypeError, ValueError):
        s = 0
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{ss:02d}"
    return f"{m:02d}:{ss:02d}"


def sanitize_path_component(name: str, fallback: str = "course") -> str:
    s = str(name or "").strip()
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s)
    s = s.strip(" .")
    return s or fallback


def normalize_relpath(path: str) -> str:
    return str(path or "").replace("\\", "/").lstrip("/")


def md_escape_cell(text: Any) -> str:
    s = str(text if text is not None else "")
    s = s.replace("\r", " ").replace("\n", " ")
    s = s.replace("|", "\\|")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def md_link(path: str, label: Optional[str] = None) -> str:
    rel = normalize_relpath(path)
    if not rel:
        return "—"
    # 路径含空格/括号时用 angle-bracket 目标避免 Markdown 解析歧义
    target = rel.replace(" ", "%20") if " " in rel else rel
    text = md_escape_cell(label if label is not None else rel)
    return f"[{text}]({target})"


def _thumb_markdown(relpath: str, alt: str = "缩略图") -> str:
    rel = normalize_relpath(relpath)
    if not rel:
        return "—"
    target = rel.replace(" ", "%20") if " " in rel else rel
    return f"[![{alt}]({target})]({target})"


def interval_counts(manifest: dict) -> dict:
    counts = {"total": 0, "visual": 0, "visual+subtitle": 0, "subtitle_suspect": 0, "sliced": 0, "pending": 0, "failed": 0}
    for lesson in manifest.get("lessons") or []:
        for it in lesson.get("intervals") or []:
            counts["total"] += 1
            src = str(it.get("source") or it.get("type") or "visual")
            if src in counts:
                counts[src] += 1
            status = str(it.get("clip_status") or "pending")
            if status in ("done", "skipped_valid", "skipped_existing"):
                counts["sliced"] += 1
            elif status == "failed":
                counts["failed"] += 1
            else:
                counts["pending"] += 1
    return counts


def copy_interval_thumbnails(manifest: dict, output_dir: Path, cache_dir: Path) -> int:
    """把代表缩略图从 cache/thumbs 复制到输出目录，保证 Markdown 相对路径可直接预览。"""
    copied = 0
    for lesson in manifest.get("lessons") or []:
        sub_id = str(lesson.get("sub_id") or "")
        for it in lesson.get("intervals") or []:
            rel = normalize_relpath(it.get("thumb_relpath") or "")
            if not rel:
                continue
            src = cache_dir / "thumbs" / sub_id / f"{int(round(float(it.get('thumb_sec') or 0))):06d}.jpg"
            dst = output_dir / rel
            if src.exists() and src.stat().st_size > 0:
                try:
                    if not dst.exists() or dst.stat().st_size != src.stat().st_size:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src, dst)
                    copied += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning("复制缩略图失败 %s -> %s: %s", src, dst, exc)
            else:
                # 若目标已存在（例如用户手工整理过），保留；否则提示
                if not dst.exists():
                    logger.debug("缩略图缓存不存在，无法复制: %s", src)
    return copied


def _render_summary_table(manifest: dict) -> list[str]:
    lines = [
        "| 课次 | 日期 | 节次 | 主讲 | 总时长 | Demo 区间 | 来源统计 |",
        "| --- | --- | --- | --- | --- | ---: | --- |",
    ]
    for lesson in manifest.get("lessons") or []:
        idx = lesson.get("index")
        title_date = str(lesson.get("date") or "")
        period = str(lesson.get("period") or "")
        if lesson.get("lecturer"):
            teacher_txt = str(lesson.get("lecturer"))
        else:
            teachers = lesson.get("teachers") or []
            teacher_txt = " / ".join([str(t) for t in teachers if t]) or "—"
        status = lesson.get("status") or "ok"
        intervals = lesson.get("intervals") or []
        if status != "ok":
            reason = md_escape_cell(str(lesson.get("error") or ("未生成回放" if status == "unavailable" else status)))
            lines.append(f"| 第 {idx} 讲 | {md_escape_cell(title_date)} | {md_escape_cell(period)} | {md_escape_cell(teacher_txt)} | — | 跳过 | {reason} |")
            continue
        counts = {"visual": 0, "visual+subtitle": 0, "subtitle_suspect": 0}
        for it in intervals:
            src = str(it.get("source") or it.get("type") or "")
            counts[src] = counts.get(src, 0) + 1
        parts = []
        if counts.get("visual"):
            parts.append(f"visual {counts['visual']}")
        if counts.get("visual+subtitle"):
            parts.append(f"visual+subtitle {counts['visual+subtitle']}")
        if counts.get("subtitle_suspect"):
            parts.append(f"subtitle_suspect {counts['subtitle_suspect']}")
        src_txt = " · ".join(parts) if parts else "—"
        lines.append(
            f"| 第 {idx} 讲 | {md_escape_cell(title_date)} | {md_escape_cell(period)} | {md_escape_cell(teacher_txt)} | "
            f"{fmt_duration(lesson.get('duration_sec') or 0)} | {len(intervals)} | {md_escape_cell(src_txt)} |"
        )
    return lines


def _render_lesson(lesson: dict) -> list[str]:
    lines: list[str] = []
    idx = lesson.get("index")
    sub_id = str(lesson.get("sub_id") or "")
    date = str(lesson.get("date") or "")
    period = str(lesson.get("period") or lesson.get("title") or "")
    if lesson.get("lecturer"):
        teacher_txt = str(lesson.get("lecturer"))
    else:
        teachers = lesson.get("teachers") or []
        teacher_txt = " / ".join([str(t) for t in teachers if t]) or "未知"
    lines.append(f"### 第 {idx} 讲 · {date} {period}（sub_id `{sub_id}`）")
    lines.append("")
    status = lesson.get("status") or "ok"
    if status != "ok":
        reason = lesson.get("error") or ("尚未生成视频流" if status == "unavailable" else status)
        lines.append(f"> [!note] 本节未参与检测：{reason}")
        lines.append("")
        return lines
    meta_bits = [
        f"主讲：{teacher_txt}",
        f"总时长：{fmt_duration(lesson.get('duration_sec') or 0)}（{float(lesson.get('duration_sec') or 0):.0f}s）",
        f"截图：{lesson.get('snapshot_count', 0)} 张",
        f"字幕：{lesson.get('subtitle_count', 0)} 条",
        f"视觉命中帧：{lesson.get('visual_hit_count', 0)}",
    ]
    if lesson.get("subtitle_source"):
        meta_bits.append(f"字幕来源：{lesson.get('subtitle_source')}")
    if lesson.get("snapshot_time_mode") and lesson.get("snapshot_time_mode") not in ("relative_sec", "unknown"):
        meta_bits.append(f"截图时间换算：{lesson.get('snapshot_time_mode')}")
    lines.append("- " + " · ".join(meta_bits))
    lines.append("")
    intervals = lesson.get("intervals") or []
    if not intervals:
        lines.append("未检测到 Demo 区间。")
        lines.append("")
        return lines

    lines.append("| # | Demo 时间段 | 时长 | 置信来源 | 暗色占比 | 代表缩略图 | 字幕摘要 | 切片视频相对路径 |")
    lines.append("| ---: | --- | ---: | --- | ---: | --- | --- | --- |")
    suspect_notes: list[str] = []
    for it in intervals:
        num = int(it.get("index") or 0)
        src = str(it.get("source") or it.get("type") or "visual")
        start_txt = fmt_mmss(it.get("start_sec"))
        end_txt = fmt_mmss(it.get("end_sec"))
        dur_txt = fmt_duration(it.get("duration_sec") or (float(it.get("end_sec") or 0) - float(it.get("start_sec") or 0)))
        dark = f"{float(it.get('dark_ratio') or 0):.2f}"
        thumb_rel = normalize_relpath(it.get("thumb_relpath") or "")
        thumb_md = _thumb_markdown(thumb_rel)
        if thumb_rel:
            thumb_md += f"<br>`{thumb_rel}`"
        summary = md_escape_cell(it.get("subtitle_summary") or "—")
        clip_rel = normalize_relpath(it.get("clip_relpath") or "")
        status_clip = str(it.get("clip_status") or "pending")
        if clip_rel:
            clip_md = md_link(clip_rel)
        else:
            clip_md = "—"
        if status_clip == "done":
            clip_md += "<br>已切片"
        elif status_clip == "failed":
            clip_md += "<br>切片失败：" + md_escape_cell(str(it.get("clip_error") or "unknown")[:80])
        elif status_clip == "pending":
            clip_md += "<br>待切片" + ("（suspect 默认跳过）" if src == "subtitle_suspect" else "")
        label = md_escape_cell(it.get("label") or "")
        lines.append(
            f"| {num:02d} | {start_txt} - {end_txt} | {dur_txt} | `{src}` | {dark} | {thumb_md} | {summary} | {clip_md} |"
        )
        if src == "subtitle_suspect":
            dense = it.get("dense_regions") or []
            ev = []
            for r in dense[:2]:
                kws = "、".join(f"{k}×{v}" for k, v in (r.get("keywords") or {}).items())
                ev.append(f"{fmt_mmss(r.get('start_sec'))}-{fmt_mmss(r.get('end_sec'))} 命中 {r.get('hits')} 次（{kws}）")
            note = f"- 片段 {num:02d}（{label or 'demo'}）：核心 {fmt_mmss(it.get('core_start_sec'))} - {fmt_mmss(it.get('core_end_sec'))}，关键词命中 {it.get('subtitle_hits', 0)} 次 / {it.get('subtitle_hit_items', 0)} 条字幕（{it.get('keyword_density_per_min', 0)} 次/分钟）"
            if ev:
                note += "；高密度窗口：" + "；".join(ev)
            suspect_notes.append(note)
    lines.append("")
    if suspect_notes:
        lines.append("> [!warning] subtitle_suspect 为字幕高密度兜底，切片前请人工核对缩略图与字幕")
        for n in suspect_notes:
            lines.append("> " + n)
        lines.append("")
    concat_rel = normalize_relpath(lesson.get("concat_relpath") or "")
    if concat_rel:
        lines.append(f"- 本节合集（`--concat`）：{md_link(concat_rel)}")
        lines.append("")
    return lines


def render_markdown(manifest: dict) -> str:
    """根据 manifest 生成 demo_index.md 文本（不依赖网络）。"""
    course_name = str(manifest.get("course_name") or manifest.get("course_id") or "课程")
    course_id = str(manifest.get("course_id") or "")
    counts = interval_counts(manifest)
    lessons = manifest.get("lessons") or []
    ok_lessons = [l for l in lessons if (l.get("status") or "ok") == "ok"]
    skipped_lessons = [l for l in lessons if (l.get("status") or "ok") != "ok"]
    generated = str(manifest.get("generated_at") or "")

    lines: list[str] = []
    # Obsidian frontmatter
    lines.append("---")
    lines.append(f"course: {json.dumps(course_name, ensure_ascii=False)}")
    lines.append(f"course_id: {json.dumps(course_id, ensure_ascii=False)}")
    lines.append(f"generated_at: {json.dumps(generated, ensure_ascii=False)}")
    lines.append("tags:")
    lines.append("  - 智云课堂")
    lines.append("  - Demo索引")
    lines.append("---")
    lines.append("")
    lines.append(f"# {course_name} · 智云课堂 Demo 复习索引")
    lines.append("")
    scope = manifest.get("scan_scope") or "full"
    scope_txt = "单课扫描" if scope == "single" else "整学期扫描"
    cat_count = manifest.get("catalogue_lesson_count")
    scope_extra = f"（课程目录共 {cat_count} 节）" if scope == "single" and cat_count else ""
    lines.append(f"> 生成时间：{generated or '—'} · 扫描范围：{scope_txt}{scope_extra} · course_id `{course_id}`")
    lines.append("")
    lines.append("## 概览")
    lines.append("")
    lines.append(f"- 参与检测课次：{len(ok_lessons)} / {len(lessons)}（跳过/未生成回放 {len(skipped_lessons)} 节）")
    lines.append(f"- 检出区间：**{counts['total']}** 个（`visual` {counts['visual']} · `visual+subtitle` {counts['visual+subtitle']} · `subtitle_suspect` {counts['subtitle_suspect']}）")
    lines.append(f"- 切片状态：已切片 {counts['sliced']} · 失败 {counts['failed']} · 待切片 {counts['pending']}")
    lines.append("- 区间已含前后缓冲（默认前 15s / 后 30s），相邻间隔 ≤ 90s 已合并；`subtitle_suspect` 为白底/弱视觉实操的字幕兜底，请人工复核后再切片（默认不自动切片，`slice --include-suspect` 可包含）。")
    lines.append("")
    lines.append("## 课次汇总")
    lines.append("")
    lines.extend(_render_summary_table(manifest))
    lines.append("")

    for lesson in lessons:
        lines.extend(_render_lesson(lesson))

    if skipped_lessons:
        lines.append("## 跳过 / 未生成回放的课次")
        lines.append("")
        for l in skipped_lessons:
            reason = md_escape_cell(str(l.get("error") or "未生成回放"))
            lines.append(f"- 第 {l.get('index')} 讲 · {l.get('date', '')} {l.get('period', '')}（sub_id `{l.get('sub_id')}`）：{reason}")
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("说明：时间格式为 `MM:SS`；暗色占比为区间内命中截图的峰值 `dark_ratio`；缩略图与切片视频路径均相对于本文件所在目录。")
    lines.append("")
    return "\n".join(lines)


def write_manifest(manifest: dict, output_dir: Path, cfg: dict) -> Path:
    out_cfg = cfg.get("output") or {}
    filename = out_cfg.get("manifest_filename") or "manifest.json"
    path = output_dir / filename
    save_json_atomic(path, manifest)
    return path


def write_markdown(manifest: dict, output_dir: Path, cfg: dict) -> Path:
    out_cfg = cfg.get("output") or {}
    filename = out_cfg.get("index_filename") or "demo_index.md"
    path = output_dir / filename
    md = render_markdown(manifest)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(md)
    tmp.replace(path)
    return path


def publish_report(manifest: dict, output_dir: Path, cache_dir: Path, cfg: dict) -> tuple[Path, Path]:
    """复制缩略图并写出 manifest.json / demo_index.md，返回 (manifest_path, markdown_path)。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    copy_interval_thumbnails(manifest, output_dir, cache_dir)
    manifest_path = write_manifest(manifest, output_dir, cfg)
    markdown_path = write_markdown(manifest, output_dir, cfg)
    return manifest_path, markdown_path
