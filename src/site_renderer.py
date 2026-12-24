"""离线/在线两用 HTML 合集页面渲染（遵循 de-ai-ui 四步规范：间距秩序、视觉降噪、线性图标、文案提纯）。

设计约束：
- 浅色中性画布 + 白色卡片，单一产品主色（少量用于激活态/核心数字/焦点），无蓝紫渐变与发光描边；
- 8px 间距栅格：外边距 24/32、模块间距 20/24/40、卡片内边距 20、卡片间距 20、圆角 14/10/6；
- 0 个装饰 Emoji；仅用 1.5px 等线宽内联 SVG 线性图标（搜索、外链、下载、合集标识）；
- 所有数字使用 tabular-nums；
- 同时支持离线 zip（相对路径 videos/）与 GitHub Pages 在线播放（data-online-src → Release 资源）。
"""

from __future__ import annotations

import html
import re
from datetime import datetime
from typing import Any


def online_asset_name(sub_id: str, idx: int) -> str:
    return f"v_{sub_id}_{int(idx):02d}.mp4"


def _esc(v: Any) -> str:
    return html.escape(str(v if v is not None else ""), quote=True)


def _fmt_hm(sec: Any) -> str:
    try:
        s = max(0, int(round(float(sec))))
    except (TypeError, ValueError):
        s = 120
    h, rem = divmod(s, 3600)
    m, _ = divmod(rem, 60)
    if h:
        return f"{h} 小时 {m:02d} 分"
    return f"{m} 分 {s % 60:02d} 秒"


_ICON_SEARCH = (
    '<svg class="ico" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<circle cx="11" cy="11" r="7"></circle><path d="m20 20-3.2-3.2"></path></svg>'
)
_ICON_MARK = (
    '<svg class="mark-ico" viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="3" y="4" width="18" height="16" rx="3"></rect><path d="M10 9.2v5.6l4.8-2.8L10 9.2Z"></path></svg>'
)
_ICON_EXT = (
    '<svg class="ico" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M14 4h6v6"></path><path d="M20 4 11 13"></path><path d="M18 14v4a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4"></path></svg>'
)
_ICON_DL = (
    '<svg class="ico" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" '
    'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M12 4v11"></path><path d="m7.5 10.5 4.5 4.5 4.5-4.5"></path><path d="M5 19h14"></path></svg>'
)


def render_html(manifest: dict, clips: list[dict], online_base_url: str = "", prefer_online_source: bool = False) -> str:
    course_name = str(manifest.get("course_name") or "课程")
    course_id = str(manifest.get("course_id") or "")
    generated = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    online_base = (online_base_url or "").strip()
    if online_base and not online_base.endswith("/"):
        online_base += "/"

    total = len(clips)
    rec_count = sum(1 for c in clips if c["recommended"])
    sus_count = total - rec_count
    rec_dur = sum(c["duration_sec"] for c in clips if c["recommended"])
    all_dur = sum(c["duration_sec"] for c in clips)
    total_size_gb = sum(c["clip_size_bytes"] for c in clips) / (1024 ** 3)
    scanned_ok = sum(1 for l in manifest.get("lessons") or [] if (l.get("status") or "ok") == "ok")
    catalogue_n = manifest.get("catalogue_lesson_count") or len(manifest.get("lessons") or [])
    lesson_count_with_clips = len({c["sub_id"] for c in clips})
    time_estimated = any(c.get("time_estimated") for c in clips)

    groups: list[tuple[dict, list[dict]]] = []
    by_sub: dict[str, list[dict]] = {}
    for c in clips:
        by_sub.setdefault(c["sub_id"], []).append(c)
    lesson_meta = {str(l.get("sub_id")): l for l in manifest.get("lessons") or []}
    for sub_id, items in by_sub.items():
        groups.append((lesson_meta.get(sub_id, {}), items))

    option_html = ['<option value="">全部课次</option>']
    for lm, items in groups:
        sub_id = str(lm.get("sub_id") or items[0]["sub_id"])
        idx = lm.get("index") or items[0]["lesson_index"]
        date = items[0]["lesson_date"]
        period = items[0]["period"]
        rec_n = sum(1 for x in items if x["recommended"])
        sus_n = len(items) - rec_n
        meta = f"推荐 {rec_n}" + (f" · 兜底 {sus_n}" if sus_n else "")
        option_html.append(f'<option value="{_esc(sub_id)}">第 {_esc(idx)} 讲 · {_esc(date)} {_esc(period)}（{meta}）</option>')

    blocks_html: list[str] = []
    for lm, items in groups:
        sub_id = str(lm.get("sub_id") or items[0]["sub_id"])
        idx = lm.get("index") or items[0]["lesson_index"]
        first = items[0]
        rec_n = sum(1 for x in items if x["recommended"])
        sus_n = len(items) - rec_n
        teacher = _esc(first["lecturer"] or "—")
        dur_lesson = float(lm.get("duration_sec") or 0)
        counts_html = f'<span class="lesson-count"><i class="dot dot-primary"></i>推荐 {rec_n}</span>'
        if sus_n:
            counts_html += f'<span class="lesson-count"><i class="dot dot-warn"></i>兜底 {sus_n}</span>'
        blocks_html.append(
            f'<section class="lesson-block" data-lesson="{_esc(sub_id)}">\n'
            f'  <div class="lesson-head">\n'
            f'    <div class="lesson-title"><span class="lesson-no">第 {_esc(idx)} 讲</span>'
            f'<h2>{_esc(first["date_display"])} · {_esc(first["period"])}</h2></div>\n'
            f'    <div class="lesson-meta"><span>主讲 {teacher}</span><span>回放 {_esc(_fmt_hm(dur_lesson))}</span>'
            f'<span>sub_id <code>{_esc(sub_id)}</code></span>{counts_html}</div>\n'
            f'  </div>\n  <div class="grid">\n'
        )
        for c in items:
            suspect = not c["recommended"]
            kind_cls = "source-suspect" if suspect else "source-rec"
            online_src = ""
            source_src = c["video_arc"]
            if online_base:
                online_url = online_base + online_asset_name(c["sub_id"], int(c["index"]))
                if prefer_online_source:
                    # GitHub Pages 专用页面：直接把在线视频写入 <source src>，不先请求不存在的本地 videos/ 路径
                    source_src = online_url
                else:
                    online_src = f' data-online-src="{_esc(online_url)}"'
            kw_chips = "".join(f'<span class="kw">{_esc(k)}<em>{_esc(v)}</em></span>' for k, v in c["keywords"])
            if not kw_chips:
                kw_chips = '<span class="kw kw-muted">字幕未命中关键词</span>'
            poster_attr = f' poster="{_esc(c["thumb_arc"])}"' if c["thumb_arc"] else ""
            time_note = "（按课表时间估算）" if c.get("time_estimated") else ""
            excerpt_html = ""
            if c["subtitle_excerpt"] and c["subtitle_excerpt"] not in c["topic_summary"]:
                excerpt_html = (
                    f'<p class="excerpt"><span class="excerpt-label">字幕节选</span>'
                    f'{_esc(c["subtitle_excerpt"])}</p>'
                )
            dot_html = '<i class="dot dot-warn"></i>' if suspect else '<i class="dot dot-light"></i>'
            blocks_html.append(
                f'    <article class="card" data-lesson="{_esc(sub_id)}" data-recommended="{"0" if suspect else "1"}" data-source="{_esc(c["source"])}" data-search="{_esc(c["search_text"])}">\n'
                f'      <div class="video-wrap">\n'
                f'        <video controls preload="none" playsinline{poster_attr}{online_src}>\n'
                f'          <source src="{_esc(source_src)}" type="video/mp4">\n'
                f'          当前浏览器不支持 HTML5 视频，请直接打开 <a href="{_esc(source_src)}">MP4 文件</a>\n'
                f'        </video>\n'
                f'        <span class="badge source-badge {kind_cls}">{dot_html}{_esc(c["kind_label"])}</span>\n'
                f'        <span class="badge time-badge num">{_esc(c["duration_fmt"])}</span>\n'
                f'      </div>\n'
                f'      <div class="card-body">\n'
                f'        <div class="card-top"><span class="clip-no">片段 {int(c["index"]):02d}</span><span class="source-tag">{_esc(c["source"])}</span></div>\n'
                f'        <h3>{_esc(c["topic_title"])}</h3>\n'
                f'        <div class="topic"><span class="topic-label">主题概括</span><p>{_esc(c["topic_summary"])}</p></div>\n'
                f'        <dl class="meta">\n'
                f'          <div><dt>上课时间</dt><dd>{_esc(c["date_display"])} · {_esc(c["period"])}</dd></div>\n'
                f'          <div><dt>具体时间点{time_note}</dt><dd class="num time-strong">{_esc(c["clock_start"])} – {_esc(c["clock_end"])}</dd></div>\n'
                f'          <div><dt>视频内位置</dt><dd class="num">{_esc(c["video_range"])}<span class="muted">（时长 {_esc(c["duration_fmt"])}）</span></dd></div>\n'
                f'          <div><dt>主讲 / 课次</dt><dd>{teacher} · 第 {_esc(c["lesson_index"])} 讲</dd></div>\n'
                f'        </dl>\n'
                f'        <div class="kw-row">{kw_chips}</div>\n'
                f'{excerpt_html}\n'
                f'        <div class="card-foot">\n'
                f'          <a class="link-quiet" href="{_esc(c["video_arc"])}" target="_blank" rel="noopener">{_ICON_EXT}<span>打开 MP4</span></a>\n'
                f'          <a class="btn-quiet" href="{_esc(c["video_arc"])}" download>{_ICON_DL}<span>下载</span></a>\n'
                f'        </div>\n'
                f'      </div>\n'
                f'    </article>\n'
            )
        blocks_html.append("  </div>\n</section>")

    note_time = "；部分课次缺少回放开始时间，已按课表时间估算" if time_estimated else ""
    online_attr = f' data-online-base="{_esc(online_base)}"' if online_base else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(course_name)} · 智云课堂 Demo 合集</title>
<style>
:root {{
  --font-sans: "Plus Jakarta Sans", "Inter", "Geist", "MiSans", "PingFang SC", "HarmonyOS Sans SC", "Noto Sans SC", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --font-mono: "JetBrains Mono", "Geist Mono", "Roboto Mono", ui-monospace, SFMono-Regular, Consolas, monospace;
  --canvas: #F5F5F7;
  --surface: #FFFFFF;
  --surface-2: #F1F1F3;
  --surface-3: #ECECEF;
  --ink: #111827;
  --ink-2: #4B5563;
  --ink-3: #8E95A2;
  --line: rgba(15, 23, 42, 0.07);
  --primary: #1F5BD8;
  --primary-soft: #EEF3FF;
  --warn-ink: #92400E;
  --warn-bg: #FEF3C7;
  --r-panel: 20px;
  --r-card: 14px;
  --r-control: 10px;
  --r-chip: 6px;
  --shadow-card: 0 1px 2px rgba(15, 23, 42, 0.04);
  --shadow-pop: 0 4px 16px rgba(15, 23, 42, 0.06);
}}
* {{ box-sizing: border-box; }}
html {{ scroll-behavior: smooth; }}
body {{ margin: 0; background: var(--canvas); color: var(--ink); font-family: var(--font-sans); font-size: 14px; line-height: 1.6; -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; }}
a {{ color: inherit; }}
.num, .stat-value, .time-badge, .result-info, .kw em, .tab small, .time-strong, .source-tag, code {{
  font-variant-numeric: tabular-nums lining-nums;
  font-feature-settings: "tnum" 1, "lnum" 1;
}}
code {{ font-family: var(--font-mono); font-size: 12px; color: var(--ink-2); }}
.container {{ max-width: 1280px; margin: 0 auto; padding: 0 32px; }}
.ico {{ flex: 0 0 auto; display: inline-block; vertical-align: -2px; }}

/* ---------- Header ---------- */
.top {{ padding: 40px 0 24px; }}
.brand-row {{ display: flex; align-items: center; gap: 12px; margin-bottom: 20px; }}
.brand-mark {{ width: 36px; height: 36px; border-radius: 10px; background: var(--primary-soft); color: var(--primary); display: inline-flex; align-items: center; justify-content: center; flex: 0 0 auto; }}
.brand-text {{ display: flex; flex-direction: column; gap: 0; line-height: 1.4; }}
.brand-text strong {{ font-size: 13px; font-weight: 600; color: var(--ink); letter-spacing: 0.01em; }}
.brand-text span {{ font-size: 12px; color: var(--ink-3); }}
.page-title {{ margin: 0 0 8px; font-size: clamp(24px, 2.6vw, 30px); font-weight: 600; letter-spacing: -0.02em; line-height: 1.3; color: var(--ink); }}
.page-sub {{ margin: 0; font-size: 14px; color: var(--ink-2); max-width: 760px; }}
.page-sub .num {{ color: var(--ink); font-weight: 600; }}

/* ---------- Overview stats ---------- */
.overview {{ background: var(--surface); border-radius: var(--r-panel); padding: 24px; display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 0; margin-bottom: 16px; }}
.stat {{ padding: 0 20px; min-width: 0; }}
.stat:first-child {{ padding-left: 0; }}
.stat:last-child {{ padding-right: 0; }}
.stat + .stat {{ border-left: 1px solid var(--line); }}
.stat-label {{ display: block; font-size: 12px; font-weight: 500; color: var(--ink-3); margin-bottom: 8px; }}
.stat-value {{ display: block; font-size: 24px; font-weight: 600; line-height: 1.25; letter-spacing: -0.01em; color: var(--ink); white-space: nowrap; }}
.stat-value.is-primary {{ color: var(--primary); }}
.stat-unit {{ font-size: 12px; font-weight: 500; color: var(--ink-3); margin-left: 4px; letter-spacing: 0; }}
.page-note {{ margin: 0 0 24px; font-size: 12.5px; color: var(--ink-3); line-height: 1.7; }}

/* ---------- Toolbar ---------- */
.toolbar {{ position: sticky; top: 0; z-index: 30; background: rgba(245, 245, 247, 0.92); backdrop-filter: blur(12px); border-bottom: 1px solid var(--line); }}
.toolbar-inner {{ display: flex; flex-wrap: wrap; align-items: center; gap: 16px; padding-top: 12px; padding-bottom: 12px; }}
.tabs {{ display: inline-flex; align-items: center; gap: 4px; background: var(--surface-3); border-radius: 999px; padding: 4px; height: 40px; }}
.tab {{ appearance: none; border: 0; background: transparent; color: var(--ink-2); font: inherit; font-size: 13px; font-weight: 600; height: 32px; padding: 0 16px; border-radius: 999px; cursor: pointer; display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; transition: background-color .15s ease, color .15s ease; }}
.tab small {{ font-size: 11.5px; font-weight: 500; color: var(--ink-3); }}
.tab:hover {{ color: var(--ink); }}
.tab.active {{ background: var(--surface); color: var(--primary); box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08); }}
.tab.active small {{ color: var(--primary); opacity: .7; }}
.tab:focus-visible, .search-input:focus-visible, .lesson-select:focus-visible, .btn-quiet:focus-visible, .link-quiet:focus-visible {{ outline: 2px solid var(--primary); outline-offset: 2px; }}
.search-box {{ position: relative; flex: 1 1 240px; min-width: 200px; }}
.search-box .ico {{ position: absolute; left: 12px; top: 50%; transform: translateY(-50%); color: var(--ink-3); pointer-events: none; }}
.search-input {{ width: 100%; height: 40px; border: 1px solid var(--line); border-radius: var(--r-control); background: var(--surface); padding: 0 12px 0 36px; font: inherit; font-size: 13px; color: var(--ink); }}
.search-input::placeholder {{ color: var(--ink-3); }}
.search-input:focus {{ outline: none; border-color: rgba(31, 91, 216, 0.45); box-shadow: 0 0 0 3px rgba(31, 91, 216, 0.10); }}
.lesson-select {{ height: 40px; max-width: 300px; border: 1px solid var(--line); border-radius: var(--r-control); background: var(--surface); padding: 0 32px 0 12px; font: inherit; font-size: 13px; color: var(--ink-2); cursor: pointer; }}
.lesson-select:focus {{ outline: none; border-color: rgba(31, 91, 216, 0.45); box-shadow: 0 0 0 3px rgba(31, 91, 216, 0.10); }}
.result-info {{ margin-left: auto; font-size: 12.5px; color: var(--ink-3); white-space: nowrap; }}

/* ---------- Content ---------- */
main {{ padding: 32px 0 56px; }}
  .lesson-block {{ margin: 0 0 44px; scroll-margin-top: 132px; }}
  .lesson-head {{ display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 8px 24px; padding-top: 18px; padding-bottom: 12px; margin-bottom: 20px; border-bottom: 1px solid var(--line); }}
.lesson-title {{ display: flex; flex-wrap: wrap; align-items: baseline; gap: 12px; }}
.lesson-no {{ font-size: 12px; font-weight: 600; color: var(--ink-3); letter-spacing: 0.02em; }}
.lesson-head h2 {{ margin: 0; font-size: 18px; font-weight: 600; letter-spacing: -0.01em; line-height: 1.4; color: var(--ink); }}
.lesson-meta {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; font-size: 12.5px; color: var(--ink-3); }}
.lesson-meta code {{ color: var(--ink-3); font-size: 11.5px; }}
.lesson-count {{ display: inline-flex; align-items: center; gap: 6px; color: var(--ink-2); font-weight: 500; }}
.dot {{ width: 6px; height: 6px; border-radius: 50%; display: inline-block; flex: 0 0 auto; }}
.dot-primary {{ background: var(--primary); }}
.dot-warn {{ background: #C27A16; }}
.dot-light {{ background: #D6DCE8; }}

.grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(352px, 1fr)); gap: 20px; align-items: stretch; }}
.card {{ background: var(--surface); border-radius: var(--r-card); overflow: hidden; box-shadow: var(--shadow-card); display: flex; flex-direction: column; min-width: 0; transition: box-shadow .16s ease; }}
.card:hover {{ box-shadow: var(--shadow-pop); }}
.video-wrap {{ position: relative; background: #0A0A0A; aspect-ratio: 16 / 9; }}
.video-wrap video {{ display: block; width: 100%; height: 100%; background: #0A0A0A; object-fit: contain; }}
.badge {{ position: absolute; top: 12px; display: inline-flex; align-items: center; gap: 6px; height: 24px; padding: 0 8px; border-radius: var(--r-chip); font-size: 11.5px; font-weight: 600; line-height: 1; white-space: nowrap; }}
.source-badge {{ left: 12px; background: rgba(10, 10, 10, 0.74); color: #F9FAFB; }}
.source-badge.source-suspect {{ background: rgba(254, 243, 199, 0.95); color: var(--warn-ink); }}
.source-badge.source-suspect .dot-warn {{ background: #B45309; }}
.source-badge .dot-light {{ background: #9DB8F5; }}
.time-badge {{ right: 12px; background: rgba(10, 10, 10, 0.74); color: #F9FAFB; }}
.card-body {{ padding: 20px; display: flex; flex-direction: column; gap: 16px; flex: 1; }}
.card-top {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; }}
.clip-no {{ font-size: 12px; font-weight: 600; color: var(--ink-3); letter-spacing: 0.02em; }}
.source-tag {{ font-family: var(--font-mono); font-size: 11px; color: var(--ink-3); background: var(--surface-2); border-radius: var(--r-chip); padding: 2px 6px; }}
.card[data-source="subtitle_suspect"] .source-tag {{ background: var(--warn-bg); color: var(--warn-ink); }}
.card h3 {{ margin: 0; font-size: 16px; font-weight: 600; line-height: 1.45; letter-spacing: -0.005em; color: var(--ink); }}
.topic {{ background: var(--canvas); border-radius: var(--r-control); padding: 12px 16px; }}
.topic-label {{ display: block; font-size: 11.5px; font-weight: 600; color: var(--ink-3); margin-bottom: 4px; letter-spacing: 0.02em; }}
.topic p {{ margin: 0; font-size: 13px; line-height: 1.65; color: var(--ink-2); }}
.meta {{ margin: 0; display: grid; gap: 8px; }}
.meta > div {{ display: grid; grid-template-columns: 92px minmax(0, 1fr); gap: 8px; align-items: baseline; }}
.meta dt {{ font-size: 12px; color: var(--ink-3); white-space: nowrap; }}
.meta dd {{ margin: 0; font-size: 13px; color: var(--ink-2); min-width: 0; overflow-wrap: anywhere; }}
.time-strong {{ color: var(--ink); font-weight: 600; font-size: 13.5px; letter-spacing: 0.005em; }}
.muted {{ color: var(--ink-3); }}
.kw-row {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.kw {{ display: inline-flex; align-items: center; gap: 4px; height: 24px; padding: 0 8px; border-radius: var(--r-chip); background: var(--surface-2); color: var(--ink-2); font-size: 12px; font-weight: 500; }}
.kw em {{ font-style: normal; font-size: 11px; color: var(--ink-3); margin-left: 2px; }}
.kw-muted {{ color: var(--ink-3); background: var(--canvas); }}
.excerpt {{ margin: 0; font-size: 12px; line-height: 1.65; color: var(--ink-3); }}
.excerpt-label {{ display: inline-block; font-size: 11.5px; font-weight: 600; color: var(--ink-3); margin-right: 8px; }}
.card-foot {{ margin-top: auto; padding-top: 16px; display: flex; align-items: center; justify-content: space-between; gap: 12px; }}
.link-quiet {{ display: inline-flex; align-items: center; gap: 6px; height: 36px; padding: 0 4px; font-size: 12.5px; font-weight: 600; color: var(--ink-2); text-decoration: none; border-radius: 8px; }}
.link-quiet:hover {{ color: var(--primary); }}
.btn-quiet {{ display: inline-flex; align-items: center; gap: 6px; height: 36px; padding: 0 12px; border-radius: 8px; background: var(--surface-2); color: var(--ink); font-size: 12.5px; font-weight: 600; text-decoration: none; }}
.btn-quiet:hover {{ background: var(--surface-3); }}
.empty {{ text-align: center; color: var(--ink-3); padding: 64px 16px; font-size: 14px; }}
footer {{ padding: 24px 0 48px; border-top: 1px solid var(--line); color: var(--ink-3); font-size: 12px; line-height: 1.8; }}
footer .num {{ color: var(--ink-2); }}

@media (max-width: 1080px) {{
  .overview {{ grid-template-columns: repeat(3, minmax(0, 1fr)); row-gap: 24px; }}
  .stat:nth-child(4) {{ border-left: 0; padding-left: 0; }}
  .stat:nth-child(n+4) {{ padding-top: 0; }}
}}
@media (max-width: 760px) {{
  .container {{ padding-left: 16px; padding-right: 16px; }}
  .top {{ padding: 24px 0 16px; }}
  .overview {{ padding: 20px; grid-template-columns: repeat(2, minmax(0, 1fr)); row-gap: 20px; }}
  .stat {{ padding: 0 16px; }}
  .stat:nth-child(odd) {{ border-left: 0; padding-left: 0; }}
  .stat:nth-child(even) {{ padding-right: 0; }}
  .stat-value {{ font-size: 20px; white-space: normal; }}
  .toolbar-inner {{ gap: 12px; padding-top: 12px; padding-bottom: 12px; }}
  .tabs {{ width: 100%; justify-content: space-between; }}
  .tab {{ flex: 1; justify-content: center; padding: 0 8px; }}
  .search-box {{ flex-basis: 100%; }}
  .lesson-select {{ max-width: none; flex: 1; }}
  .result-info {{ margin-left: 0; }}
  main {{ padding: 24px 0 40px; }}
  .grid {{ grid-template-columns: 1fr; gap: 16px; }}
  .card-body {{ padding: 16px; gap: 12px; }}
  .lesson-head {{ gap: 8px; }}
  .lesson-block {{ scroll-margin-top: 196px; }}
  .lesson-head h2 {{ font-size: 16px; }}
  .meta > div {{ grid-template-columns: 88px minmax(0, 1fr); }}
}}
@media (prefers-reduced-motion: reduce) {{
  html {{ scroll-behavior: auto; }}
  .card, .tab {{ transition: none; }}
}}
</style>
</head>
<body>
<header class="top">
  <div class="container">
    <div class="brand-row">
      <span class="brand-mark" aria-hidden="true">{_ICON_MARK}</span>
      <div class="brand-text"><strong>浙江大学 · 智云课堂</strong><span>2026 秋冬学期 · 计算机系统Ⅱ</span></div>
    </div>
    <h1 class="page-title">{_esc(course_name)} · 课堂 Demo 合集</h1>
    <p class="page-sub">课程目录 <span class="num">{_esc(catalogue_n)}</span> 节，已发布回放 <span class="num">{_esc(scanned_ok)}</span> 节，共整理 <span class="num">{total}</span> 个片段：推荐 Demo <span class="num">{rec_count}</span> 个，白底实操兜底 <span class="num">{sus_count}</span> 个。</p>
  </div>
</header>

<div class="container">
  <section class="overview" aria-label="合集概览">
    <div class="stat"><span class="stat-label">推荐 Demo</span><span class="stat-value is-primary">{rec_count}<span class="stat-unit">个</span></span></div>
    <div class="stat"><span class="stat-label">白底兜底</span><span class="stat-value">{sus_count}<span class="stat-unit">个</span></span></div>
    <div class="stat"><span class="stat-label">推荐片段时长</span><span class="stat-value">{_esc(_fmt_hm(rec_dur))}</span></div>
    <div class="stat"><span class="stat-label">全部片段时长</span><span class="stat-value">{_esc(_fmt_hm(all_dur))}</span></div>
    <div class="stat"><span class="stat-label">视频体积</span><span class="stat-value">{total_size_gb:.2f}<span class="stat-unit">GB</span></span></div>
    <div class="stat"><span class="stat-label">含片段课次</span><span class="stat-value">{lesson_count_with_clips}<span class="stat-unit">节</span></span></div>
  </section>
  <p class="page-note">具体时间点按每节课回放开始时间换算，与教室钟表可能相差约 1 分钟{_esc(note_time)}。白底兜底由连续 60 秒字幕关键词密度触发，含少量理论课误报，默认在「推荐 Demo」中隐藏。</p>
</div>

<div class="toolbar">
  <div class="container toolbar-inner">
    <div class="tabs" role="tablist" aria-label="片段类型筛选">
      <button class="tab active" data-filter="recommended" type="button" role="tab" aria-selected="true">推荐 Demo<small>{rec_count}</small></button>
      <button class="tab" data-filter="suspect" type="button" role="tab" aria-selected="false">白底兜底<small>{sus_count}</small></button>
      <button class="tab" data-filter="all" type="button" role="tab" aria-selected="false">全部<small>{total}</small></button>
    </div>
    <div class="search-box">{_ICON_SEARCH}<input id="search" class="search-input" type="search" placeholder="搜索主题、关键词、日期或主讲" aria-label="搜索片段" autocomplete="off"></div>
    <select id="lessonSelect" class="lesson-select" aria-label="按课次筛选">{''.join(option_html)}</select>
    <span class="result-info" id="resultInfo">显示 {total} / {total} 个片段</span>
  </div>
</div>

<main class="container"{online_attr}>
  <div id="empty" class="empty" hidden>没有符合当前筛选条件的片段。</div>
  {''.join(blocks_html)}
</main>

<footer>
  <div class="container">
    数据来源：智云课堂课程回放。片段为 1920×1080 H.264/AAC 无损切片，画面为教室录播（教师与投影）。本页生成于 {_esc(generated)}，课程 {_esc(course_name)} · course_id {_esc(course_id)}，仅供个人复习使用。
  </div>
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

  // GitHub Pages 在线观看：直接设置 video.src 并 load()，触发媒体资源重新选择；
  // 仅修改 <source> 的 src 属性不会让已选定的媒体资源切换（会导致仍去请求不存在的本地 videos/ 路径）。
  // 本地解压 zip 打开时继续使用相对路径 videos/。
  var isOnline = /\\.github\\.io$/i.test(location.hostname) && /^https?:$/.test(location.protocol);
  if (isOnline) {{
    var onlineVideos = document.querySelectorAll('video[data-online-src]');
    for (var i = 0; i < onlineVideos.length; i++) {{
      var online = onlineVideos[i].getAttribute('data-online-src');
      if (online) {{
        onlineVideos[i].setAttribute('src', online);
        onlineVideos[i].load();
      }}
    }}
  }}

  // 同一页面只允许一个视频播放：打开新视频时自动暂停其他正在播放的视频。
  var allVideos = Array.prototype.slice.call(document.querySelectorAll('video'));
  allVideos.forEach(function (video) {{
    video.addEventListener('play', function () {{
      allVideos.forEach(function (other) {{
        if (other !== video && !other.paused) {{ other.pause(); }}
      }});
    }});
  }});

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
      tabs.forEach(function (t) {{ t.classList.remove('active'); t.setAttribute('aria-selected', 'false'); }});
      tab.classList.add('active');
      tab.setAttribute('aria-selected', 'true');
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
    if (state.lesson) {{
      var target = blocks.find(function (b) {{ return b.style.display !== 'none'; }});
      if (target) {{ target.scrollIntoView({{ block: 'start' }}); }}
    }}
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
