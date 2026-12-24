"""zju-demo-extractor CLI.

用法:
    python -m src.cli inspect --har session.har
    python -m src.cli scan --course-id 86797 [--sub-id 2036612] [--dark-ratio 0.45]
    python -m src.cli slice --manifest output/.../manifest.json [--workers 2] [--concat] [--include-suspect]
    python -m src.cli run --course-id 86797
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from . import __version__
from .api_client import (
    ApiClient,
    AuthError,
    StreamUnavailableError,
    ZjuError,
    load_config,
    resolve_under,
)
from . import detector as detector_mod
from . import exporter
from . import reporter
from . import slicer

logger = logging.getLogger("zju_demo_extractor")
ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------

def setup_logging(verbose: bool = False) -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"))
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)
    logging.getLogger("PIL").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# inspect
# ---------------------------------------------------------------------------

def cmd_inspect(args: argparse.Namespace) -> int:
    script_path = ROOT / "scripts" / "inspect_har.py"
    if not script_path.exists():
        logger.error("找不到解析脚本: %s", script_path)
        return 2
    spec = importlib.util.spec_from_file_location("zju_inspect_har", str(script_path))
    if spec is None or spec.loader is None:
        logger.error("无法加载解析脚本: %s", script_path)
        return 2
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    har_list = list(args.har or ["session.har"])
    out_path = str(Path(args.config).expanduser())
    argv = ["--har", *har_list, "--out", out_path]
    if args.login:
        argv.append("--login")
    if args.username:
        argv += ["--username", args.username]
    if args.password:
        argv += ["--password", args.password]
    return int(mod.main(argv))


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------

def _compact_shot(s: dict) -> dict:
    keys = ("sec", "end_sec", "dark_ratio", "edge_density", "center_dark_ratio", "bright_ratio", "blue_banner_ratio", "visual_hit", "suspect_hit", "visual_reject_reasons", "img_url")
    return {k: s.get(k) for k in keys}


def _scan_lessons(
    *,
    client: ApiClient,
    cfg: dict,
    base_dir: Path,
    course_id: str,
    all_lessons: list,
    selected_lessons: list,
    cache_dir: Path,
    output_dir: Optional[Path],
    dark_ratio_override: Optional[float],
    scope: str,
    logs_prefix: str = "",
) -> tuple[dict, Path, Path, Path]:
    """扫描指定课节并写出 manifest/index。返回 (manifest, manifest_path, markdown_path, output_dir)。"""
    detector_options = cfg.get("detector") or {}
    http_cfg = cfg.get("http") or {}
    cache_cfg = cfg.get("cache") or {}
    image_workers = int(http_cfg.get("image_workers") or 6)
    cache_thumbs = bool(cache_cfg.get("thumbnails", True))
    out_cfg = cfg.get("output") or {}
    clips_template = out_cfg.get("clips_dir_template") or "clips/{sub_id}"
    thumbs_template = out_cfg.get("thumbs_dir_template") or "thumbs/{sub_id}"

    # 有效的检测配置（含 CLI --dark-ratio 覆盖），写入 manifest 以复现
    effective_detector = detector_mod.DetectorConfig.from_dict(
        detector_options, dark_ratio_override=dark_ratio_override, image_workers=image_workers, cache_thumbnails=cache_thumbs
    ).to_dict()
    suspect_auto_slice = bool(effective_detector.get("suspect_auto_slice", False))

    records: list[dict] = []
    course_name = str(cfg.get("course_name") or "").strip()
    course_teachers: list[str] = []
    total = len(selected_lessons)
    t_start = time.time()
    for pos, lm in enumerate(selected_lessons, 1):
        idx_global = next((i + 1 for i, x in enumerate(all_lessons) if x.sub_id == lm.sub_id), pos)
        rec: dict[str, Any] = {
            "index": idx_global,
            "sub_id": lm.sub_id,
            "course_id": course_id,
            "title": lm.title,
            "date": lm.date,
            "period": lm.period,
            "start_at": lm.start_at,
            "begin_time": 0.0,
            "end_at": 0.0,
            "lecturer": lm.lecturer,
            "teachers": [],
            "status": "ok",
            "error": None,
            "duration_sec": 0.0,
            "snapshot_count": 0,
            "analyzed_snapshot_count": 0,
            "subtitle_count": 0,
            "subtitle_source": "",
            "snapshot_time_mode": "unknown",
            "visual_hit_count": 0,
            "suspect_hit_count": 0,
            "intervals": [],
            "shots": [],
            "dense_regions": [],
        }
        try:
            info = client.get_fresh_stream_url(lm.sub_id, course_id)
        except StreamUnavailableError as exc:
            rec["status"] = "unavailable"
            rec["error"] = str(exc)
            records.append(rec)
            logger.info("%s[%d/%d] sub_id=%s %s -> 跳过（未生成视频流）", logs_prefix, pos, total, lm.sub_id, lm.title)
            continue
        except AuthError:
            raise
        except ZjuError as exc:
            rec["status"] = "error"
            rec["error"] = str(exc)
            records.append(rec)
            logger.error("%s[%d/%d] sub_id=%s 获取详情失败: %s", logs_prefix, pos, total, lm.sub_id, exc)
            continue

        if info.course_title and not course_name:
            course_name = info.course_title
        course_name = course_name or info.course_title
        if info.course_id:
            rec["course_id"] = info.course_id
        if info.teachers:
            rec["teachers"] = list(info.teachers)
            for t in info.teachers:
                if t not in course_teachers:
                    course_teachers.append(t)
        duration = float(info.duration_sec or 0.0)
        if duration <= 0:
            rec["status"] = "error"
            rec["error"] = "无法解析视频总时长"
            records.append(rec)
            logger.error("%s[%d/%d] sub_id=%s 无法解析视频总时长，跳过", logs_prefix, pos, total, lm.sub_id)
            continue
        rec["duration_sec"] = round(duration, 3)
        rec["begin_time"] = float(info.begin_time or 0.0)  # 回放录像开始 Unix 时间戳，用于换算具体上课钟点
        rec["end_at"] = float(info.end_at or 0.0)
        rec["selected_stream_path"] = info.selected_path
        logger.info("%s[%d/%d] sub_id=%s %s · 时长 %.0fs · 开始拉取截图与字幕（不下载视频）", logs_prefix, pos, total, lm.sub_id, lm.title, duration)

        try:
            snapshots = client.get_snapshots(
                lm.sub_id, course_id,
                duration_sec=duration, begin_time=info.begin_time, start_at=info.start_at,
            )
            rec["snapshot_time_mode"] = client.last_snapshot_mode
        except AuthError:
            raise
        except ZjuError as exc:
            rec["status"] = "error"
            rec["error"] = f"截图列表获取失败: {exc}"
            records.append(rec)
            logger.error("%s[%d/%d] sub_id=%s 截图列表失败: %s", logs_prefix, pos, total, lm.sub_id, exc)
            continue

        try:
            subtitles = client.get_subtitles(lm.sub_id, duration, course_id)
            rec["subtitle_source"] = getattr(client, "last_subtitle_source", "transcript")
        except AuthError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s[%d/%d] sub_id=%s 字幕获取失败，仅用视觉检测: %s", logs_prefix, pos, total, lm.sub_id, exc)
            subtitles = []
            rec["subtitle_source"] = "failed"

        rec["snapshot_count"] = len(snapshots)
        rec["subtitle_count"] = len(subtitles)
        try:
            det = detector_mod.detect_demo_intervals(
                sub_id=lm.sub_id,
                duration_sec=duration,
                snapshots=snapshots,
                subtitles=subtitles,
                download_fn=client.download_bytes,
                cache_dir=cache_dir,
                options=detector_options,
                dark_ratio_override=dark_ratio_override,
                image_workers=image_workers,
                cache_thumbnails=cache_thumbs,
            )
        except AuthError:
            raise
        except Exception as exc:  # noqa: BLE001
            rec["status"] = "error"
            rec["error"] = f"检测失败: {type(exc).__name__}: {exc}"
            records.append(rec)
            logger.exception("%s[%d/%d] sub_id=%s 检测异常", logs_prefix, pos, total, lm.sub_id)
            continue

        rec["analyzed_snapshot_count"] = det.get("analyzed_count", 0)
        rec["visual_hit_count"] = det.get("visual_hit_count", 0)
        rec["suspect_hit_count"] = det.get("suspect_hit_count", 0)
        rec["image_failures"] = det.get("image_failures", 0)
        rec["dense_regions"] = det.get("dense_regions", [])
        rec["shots"] = [_compact_shot(s) for s in det.get("shots", [])]

        lesson_intervals: list[dict] = []
        clip_dir = clips_template.format(sub_id=lm.sub_id, course_id=course_id).replace("\\", "/").strip("/")
        thumb_dir = thumbs_template.format(sub_id=lm.sub_id, course_id=course_id).replace("\\", "/").strip("/")
        for j, it in enumerate(det.get("intervals", []), 1):
            row = dict(it)
            row["index"] = j
            row["id"] = f"{lm.sub_id}_{j:02d}"
            slug = str(row.get("slug") or "demo")
            row["clip_relpath"] = f"{clip_dir}/{j:02d}_{slug}.mp4"
            tsec = int(round(float(row.get("thumb_sec") or 0)))
            row["thumb_relpath"] = f"{thumb_dir}/{tsec:06d}.jpg"
            row["clip_status"] = "pending"
            row["clip_error"] = None
            lesson_intervals.append(row)
        rec["intervals"] = lesson_intervals
        records.append(rec)
        sources = {"visual": 0, "visual+subtitle": 0, "subtitle_suspect": 0}
        for it in lesson_intervals:
            sources[it["source"]] = sources.get(it["source"], 0) + 1
        logger.info(
            "%s[%d/%d] sub_id=%s 完成：区间 %d（visual %d / visual+subtitle %d / subtitle_suspect %d），截图 %d 张，字幕 %d 条",
            logs_prefix, pos, total, lm.sub_id, len(lesson_intervals),
            sources["visual"], sources["visual+subtitle"], sources["subtitle_suspect"],
            rec["analyzed_snapshot_count"], len(subtitles),
        )

    course_name = course_name or f"course_{course_id}"
    if output_dir is None:
        template = out_cfg.get("course_dir_template") or "output/{course_name}"
        safe_course = reporter.sanitize_path_component(course_name, fallback=f"course_{course_id}")
        rel = template.format(
            course_name=safe_course,
            course_id=course_id,
            output_dir=out_cfg.get("dir") or "output",
        )
        output_dir = resolve_under(base_dir, rel).resolve()
    else:
        output_dir = Path(output_dir).expanduser()
        if not output_dir.is_absolute():
            output_dir = (Path.cwd() / output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    all_sources = {"visual": 0, "visual+subtitle": 0, "subtitle_suspect": 0}
    for rec in records:
        for it in rec.get("intervals") or []:
            src = it.get("source") or it.get("type")
            all_sources[src] = all_sources.get(src, 0) + 1
    total_intervals = sum(len(r.get("intervals") or []) for r in records)
    ok_records = [r for r in records if r.get("status") == "ok"]
    manifest: dict[str, Any] = {
        "version": 1,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "course_id": str(course_id),
        "course_name": course_name,
        "teachers": course_teachers or sorted({t for r in records for t in (r.get("teachers") or []) if t}),
        "scan_scope": scope,
        "catalogue_lesson_count": len(all_lessons),
        "selected_lesson_count": len(selected_lessons),
        "config": {
            "detector": effective_detector,
            "suspect_auto_slice": suspect_auto_slice,
            "index_filename": out_cfg.get("index_filename") or "demo_index.md",
            "manifest_filename": out_cfg.get("manifest_filename") or "manifest.json",
        },
        "summary": {
            "catalogue_lesson_count": len(all_lessons),
            "lesson_count": len(records),
            "scanned_ok": len(ok_records),
            "unavailable": sum(1 for r in records if r.get("status") == "unavailable"),
            "errors": sum(1 for r in records if r.get("status") == "error"),
            "interval_count": total_intervals,
            **{f"{k}_count": v for k, v in all_sources.items()},
        },
        "lessons": sorted(records, key=lambda r: r["index"]),
    }
    manifest_path, markdown_path = reporter.publish_report(
        manifest,
        output_dir,
        resolve_under(base_dir, (cfg.get("cache") or {}).get("dir") or "cache"),
        cfg,
    )
    logger.info("扫描耗时 %.1fs；共 %d 个区间（visual %d / visual+subtitle %d / subtitle_suspect %d）；扫描成功 %d 节，跳过/失败 %d 节",
                time.time() - t_start, total_intervals, all_sources["visual"], all_sources["visual+subtitle"], all_sources["subtitle_suspect"],
                len(ok_records), len(records) - len(ok_records))
    logger.info("已生成索引: %s", markdown_path)
    logger.info("已生成 manifest: %s", manifest_path)
    return manifest, manifest_path, markdown_path, output_dir


def do_scan(args: argparse.Namespace) -> tuple[int, Optional[dict], Optional[Path]]:
    cfg, base_dir = load_config(args.config)
    client = ApiClient(args.config)
    course_id = str(args.course_id or cfg.get("course_id") or "").strip()
    if not course_id:
        logger.error("缺少 course_id：请传入 --course-id 或在 config.json 中设置 course_id")
        return 2, None, None
    cache_dir = resolve_under(base_dir, (cfg.get("cache") or {}).get("dir") or "cache")
    logger.info("读取课表目录 course_id=%s ...", course_id)
    all_lessons = client.get_course_lessons(course_id)
    if not all_lessons:
        logger.error("课表为空：course_id=%s（请检查课程 ID / 登录态）", course_id)
        return 2, None, None
    sub_id = str(args.sub_id).strip() if getattr(args, "sub_id", None) else ""
    if sub_id:
        selected = [x for x in all_lessons if x.sub_id == sub_id]
        if not selected:
            logger.error("sub_id=%s 不在 course_id=%s 的课表目录中（共 %d 节）", sub_id, course_id, len(all_lessons))
            return 2, None, None
        scope = "single"
        logger.info("单课扫描模式：只处理 sub_id=%s（目录共 %d 节）", sub_id, len(all_lessons))
    else:
        selected = list(all_lessons)
        scope = "full"
        logger.info("整学期扫描模式：目录共 %d 节，预计仅拉取元数据/截图/字幕，不下载任何视频", len(all_lessons))
    output_dir = Path(args.output_dir) if getattr(args, "output_dir", None) else None
    try:
        manifest, manifest_path, md_path, out_dir = _scan_lessons(
            client=client, cfg=cfg, base_dir=base_dir, course_id=course_id,
            all_lessons=all_lessons, selected_lessons=selected, cache_dir=cache_dir,
            output_dir=output_dir, dark_ratio_override=getattr(args, "dark_ratio", None), scope=scope,
        )
    except AuthError as exc:
        logger.error("鉴权失败：%s", exc)
        return 3, None, None
    except KeyboardInterrupt:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("扫描失败: %s", exc)
        return 1, None, None

    # 面向验收：直接打印每个命中区间的关键信息（暗色占比 / 来源 / 字幕摘要）
    print("\n" + "=" * 88)
    print("检测结果摘要（供人工抽检）")
    print("=" * 88)
    any_hit = False
    for rec in manifest["lessons"]:
        for it in rec.get("intervals") or []:
            any_hit = True
            print(f"- sub_id={rec['sub_id']} {rec['date']} {rec['period']} | 片段 {it['index']:02d} | {reporter.fmt_mmss(it['start_sec'])}-{reporter.fmt_mmss(it['end_sec'])}（{it['duration_sec']:.0f}s）| 来源={it['source']} | dark_ratio={it['dark_ratio']:.3f} | edge={it['edge_density']:.3f} | 关键词命中={it['subtitle_hits']} | 标签={it['label']}")
            print(f"    字幕摘要: {it.get('subtitle_summary') or '(区间内无字幕命中)'}")
            print(f"    代表缩略图: {it['thumb_relpath']} | 切片路径(计划): {it['clip_relpath']}")
    if not any_hit:
        print("未检测到 Demo 区间。")
    print(f"\n共 {manifest['summary']['interval_count']} 个区间；输出目录：{out_dir}")
    if scope == "single" and any_hit and any(it.get("source") == "subtitle_suspect" for r in manifest["lessons"] for it in r.get("intervals") or []):
        print("提示：本课命中的是 subtitle_suspect（非黑底白字/白底源码浏览兜底），切片时请加 --include-suspect。")
    return 0, manifest, manifest_path


def cmd_scan(args: argparse.Namespace) -> int:
    code, _, _ = do_scan(args)
    return code


# ---------------------------------------------------------------------------
# slice
# ---------------------------------------------------------------------------

def do_slice(args: argparse.Namespace, manifest_path: Optional[Path] = None) -> int:
    cfg, base_dir = load_config(args.config)
    mp_arg = manifest_path or getattr(args, "manifest", None)
    if not mp_arg:
        logger.error("缺少 --manifest")
        return 2
    mp = Path(mp_arg).expanduser()
    if not mp.is_absolute():
        mp = (Path.cwd() / mp).resolve()
    if not mp.exists():
        logger.error("manifest 不存在: %s", mp)
        return 2
    slicer_cfg = cfg.get("slicer") or {}
    try:
        ffmpeg_bin = slicer.resolve_tool_path(slicer_cfg.get("ffmpeg") or "ffmpeg", base_dir, "ffmpeg")
        ffprobe_bin = slicer.resolve_tool_path(slicer_cfg.get("ffprobe") or "ffprobe", base_dir, "ffprobe")
    except slicer.FFmpegNotFoundError as exc:
        logger.error("%s", exc)
        return 2
    workers = getattr(args, "workers", None)
    if workers is None:
        workers = slicer_cfg.get("workers") or 2
    workers = max(1, int(workers))
    client = ApiClient(args.config)

    def fresh_url(sub_id: str, course_id: str):
        return client.get_fresh_stream_url(sub_id, course_id)

    logger.info("开始切片：manifest=%s，workers=%d，concat=%s，include_suspect=%s", mp, workers, bool(getattr(args, "concat", False)), bool(getattr(args, "include_suspect", False)))
    try:
        summary = slicer.slice_manifest(
            mp, cfg=cfg, base_dir=base_dir, fresh_url_callback=fresh_url,
            workers=workers, concat=bool(getattr(args, "concat", False)),
            include_suspect=bool(getattr(args, "include_suspect", False)),
            sub_id_filter=getattr(args, "sub_id", None),
            ffmpeg_bin=ffmpeg_bin, ffprobe_bin=ffprobe_bin,
        )
    except AuthError as exc:
        logger.error("鉴权失败：%s", exc)
        return 3
    except slicer.FFmpegNotFoundError as exc:
        logger.error("%s", exc)
        return 2
    except Exception as exc:  # noqa: BLE001
        logger.exception("切片失败: %s", exc)
        return 1

    # 重新生成 Markdown（更新切片状态 / concat 链接），并确保 manifest 保留最新状态
    try:
        with open(mp, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        cache_dir = resolve_under(base_dir, (cfg.get("cache") or {}).get("dir") or "cache")
        reporter.publish_report(manifest, mp.parent, cache_dir, cfg)
    except Exception as exc:  # noqa: BLE001
        logger.warning("切片后刷新 Markdown 索引失败（不影响视频）: %s", exc)

    print("\n" + "=" * 88)
    print("切片结果摘要")
    print("=" * 88)
    print(f"计划任务: {summary['total_tasks']} | 成功: {summary['done']}（新切片 {summary['newly_sliced']}，复用已存在 {summary['reused']}）| 失败: {summary['failed']}")
    print(f"跳过 suspect: {summary['skipped_suspect']}（加 --include-suspect 可包含）| 手动跳过: {summary['skipped_manual']} | 预处理警告: {len(summary.get('prep_errors') or [])}")
    for w in summary.get("prep_errors") or []:
        print(f"  [警告] {w}")
    for fitem in summary.get("failed_items") or []:
        print(f"  [失败] sub_id={fitem['sub_id']} -> {fitem['clip_relpath']}: {fitem['error']}")
    for cs in summary.get("concat") or []:
        print(f"  [合集] sub_id={cs['sub_id']} -> {cs['concat_relpath']}: {cs['status']}" + (f" ({cs.get('error','')[:100]})" if cs["status"] != "done" else ""))
    print(f"manifest: {mp}")
    print(f"索引: {mp.parent / (cfg.get('output', {}).get('index_filename') or 'demo_index.md')}")
    return 0 if summary["failed"] == 0 and not (summary.get("prep_errors") or []) else 1


def cmd_slice(args: argparse.Namespace) -> int:
    return do_slice(args)


# ---------------------------------------------------------------------------
# run = scan + slice
# ---------------------------------------------------------------------------

def cmd_run(args: argparse.Namespace) -> int:
    t0 = time.time()
    logger.info("run = scan + slice")
    code, manifest, manifest_path = do_scan(args)
    if code != 0 or manifest_path is None:
        return code
    logger.info("scan 完成，进入 slice 阶段 ...")
    # 如果 scan 参数里带了 --sub-id，切片也只做该课次（避免在 scan --sub-id 时误切其它课次）
    slice_args = argparse.Namespace(
        config=args.config,
        manifest=str(manifest_path),
        workers=getattr(args, "workers", None),
        concat=bool(getattr(args, "concat", False)),
        include_suspect=bool(getattr(args, "include_suspect", False)),
        sub_id=getattr(args, "sub_id", None),
    )
    code2 = do_slice(slice_args, manifest_path=manifest_path)
    logger.info("run 总耗时 %.1fs", time.time() - t0)
    return code2


# ---------------------------------------------------------------------------
# export：打包 HTML + MP4 + 缩略图（zip 内不含源码）
# ---------------------------------------------------------------------------

def cmd_export(args: argparse.Namespace) -> int:
    cfg, base_dir = load_config(args.config)
    mp = Path(args.manifest).expanduser()
    if not mp.is_absolute():
        mp = (Path.cwd() / mp).resolve()
    if not mp.exists():
        logger.error("manifest 不存在: %s", mp)
        return 2
    with open(mp, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    # 补全回放开始时间基准（首次生成时 scan 旧版本未保存 begin_time 的情况）
    needs_time = any(
        (l.get("status") or "ok") == "ok" and not float(l.get("begin_time") or 0) > 1_000_000_000
        for l in manifest.get("lessons") or []
    )
    if needs_time:
        try:
            client = ApiClient(args.config)
            updated = exporter.enrich_lesson_times(manifest, mp, client)
            logger.info("已补全 %d 节课的回放开始时间基准（begin_time）", updated)
        except AuthError as exc:
            logger.warning("补全 begin_time 时鉴权失败，将回退到课表开始时间: %s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("补全 begin_time 失败，将回退到课表开始时间: %s", exc)
    cache_dir = resolve_under(base_dir, (cfg.get("cache") or {}).get("dir") or "cache")
    site_dir = Path(args.site_dir).expanduser() if getattr(args, "site_dir", None) else None
    zip_path = Path(args.zip).expanduser() if getattr(args, "zip", None) else None
    online_base_url = str(getattr(args, "online_base_url", None) or "").strip()
    pages_dir = Path(args.pages_dir).expanduser() if getattr(args, "pages_dir", None) else None
    try:
        summary = exporter.build_package(
            mp,
            output_dir=mp.parent,
            cache_dir=cache_dir,
            site_dir=site_dir,
            zip_path=zip_path,
            allow_missing=bool(getattr(args, "allow_missing", False)),
            online_base_url=online_base_url,
        )
        pages_summary = None
        if pages_dir is not None:
            if not online_base_url:
                logger.error("使用 --pages-dir 时必须同时提供 --online-base-url（Release 资源前缀）")
                return 2
            pages_summary = exporter.build_pages_dir(
                mp, docs_dir=pages_dir, output_dir=mp.parent, cache_dir=cache_dir,
                online_base_url=online_base_url, allow_missing=bool(getattr(args, "allow_missing", False)),
            )
    except Exception as exc:  # noqa: BLE001
        logger.error("导出失败: %s", exc)
        return 1
    print("\n" + "=" * 88)
    print("HTML 合集打包完成（zip 内仅 index.html + MP4 + 缩略图，不含任何源码）")
    print("=" * 88)
    print(f"片段：共 {summary['clip_count']} 个（推荐 {summary['recommended_count']} / 白底兜底 {summary['suspect_count']}）")
    print(f"页面目录：{summary['site_dir']}")
    print(f"入口网页：{summary['html_path']}")
    print(f"ZIP 包：  {summary['zip_path']}（{summary['zip_size_bytes'] / (1024 ** 3):.2f} GB）")
    if pages_summary:
        print(f"Pages 目录：{pages_summary['docs_dir']}（index.html + {pages_summary['thumb_count']} 张缩略图，在线视频前缀 {pages_summary['online_base_url']}）")
    if summary.get("missing"):
        print(f"跳过未切片/缺失片段：{len(summary['missing'])} 个（--allow-missing）")
    return 0


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------

def add_common(p: argparse.ArgumentParser, *, with_output: bool = False, with_dark_ratio: bool = True) -> None:
    p.add_argument("--config", default="config.json", help="配置文件路径（默认 config.json）")
    p.add_argument("--verbose", action="store_true", help="输出调试日志")
    if with_dark_ratio:
        p.add_argument("--dark-ratio", type=float, default=None, help="覆盖视觉暗色占比阈值（默认读取配置 0.45）")
    if with_output:
        p.add_argument("--output-dir", default=None, help="扫描输出目录（默认按 output.course_dir_template 生成 output/<course_name>）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.cli",
        description="浙江大学智云课堂 Demo 自动定位与远程无损切片（PPT 时间轴视觉 + AI 字幕语义）",
    )
    parser.add_argument("--version", action="version", version=f"zju-demo-extractor {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ins = sub.add_parser("inspect", help="第一阶段：解析 HAR，输出接口体检报告并生成 config.json")
    add_common(p_ins, with_dark_ratio=False)
    p_ins.add_argument("--har", action="extend", nargs="+", default=None, help="HAR 文件路径，可多个（默认 session.har）")
    p_ins.add_argument("--login", action="store_true", help="解析后自动使用统一身份认证登录并写入新鲜 Cookie")
    p_ins.add_argument("--username", default="", help="统一身份认证账号（缺省读 ZJU_USERNAME 或已有配置）")
    p_ins.add_argument("--password", default="", help="统一身份认证密码（缺省读 ZJU_PASSWORD 或已有配置）")
    p_ins.set_defaults(func=cmd_inspect)

    p_scan = sub.add_parser("scan", help="仅拉取元数据/截图/字幕并检测，生成 manifest.json 与 demo_index.md（不下载视频）")
    add_common(p_scan, with_output=True, with_dark_ratio=True)
    p_scan.add_argument("--course-id", default=None, help="课程 ID（默认取 config.json 的 course_id）")
    p_scan.add_argument("--sub-id", default=None, help="只扫描指定 sub_id 的单节课")
    p_scan.set_defaults(func=cmd_scan)

    p_slice = sub.add_parser("slice", help="按 manifest.json 实时刷新签名 URL 并执行 FFmpeg 远程无损切片（可断点续跑）")
    add_common(p_slice, with_dark_ratio=False)
    p_slice.add_argument("--manifest", required=True, help="scan 生成的 manifest.json 路径（可手动删改后再切）")
    p_slice.add_argument("--workers", type=int, default=None, help="切片并发度（默认读取配置，建议 2）")
    p_slice.add_argument("--concat", action="store_true", help="为单节课内多个 Demo 片段额外拼接合集（ffmpeg concat -c copy）")
    p_slice.add_argument("--include-suspect", action="store_true", help="同时切片 subtitle_suspect 兜底区间（默认跳过）")
    p_slice.add_argument("--sub-id", default=None, help="只切片指定 sub_id 的片段（可选）")
    p_slice.set_defaults(func=cmd_slice)

    p_run = sub.add_parser("run", help="串联 scan + slice")
    add_common(p_run, with_output=True, with_dark_ratio=True)
    p_run.add_argument("--course-id", default=None, help="课程 ID（默认取 config.json 的 course_id）")
    p_run.add_argument("--sub-id", default=None, help="只处理指定 sub_id 的单节课")
    p_run.add_argument("--workers", type=int, default=None, help="切片并发度（默认 2）")
    p_run.add_argument("--concat", action="store_true", help="额外生成单节课合集")
    p_run.add_argument("--include-suspect", action="store_true", help="同时切片 subtitle_suspect 兜底区间")
    p_run.set_defaults(func=cmd_run)

    p_export = sub.add_parser("export", help="把已切片片段打包为可离线播放的 HTML 合集 + MP4 + 缩略图 zip（不含源码）")
    add_common(p_export, with_dark_ratio=False)
    p_export.add_argument("--manifest", required=True, help="已切片的 manifest.json 路径")
    p_export.add_argument("--zip", default=None, help="输出 zip 路径（默认 <manifest目录>/<course_name>_Demo合集.zip）")
    p_export.add_argument("--site-dir", default=None, help="解压后的站点目录（默认 <manifest目录>/<course_name>_Demo合集）")
    p_export.add_argument("--allow-missing", action="store_true", help="允许跳过尚未切片/文件缺失的片段（默认要求全部已切片）")
    p_export.add_argument("--online-base-url", default="", help="在线视频资源前缀（如 GitHub Release 下载目录）；提供后 HTML 在 *.github.io 下自动切到在线视频")
    p_export.add_argument("--pages-dir", default=None, help="额外生成 GitHub Pages 轻量目录（index.html + thumbs + .nojekyll，不含 MP4）")
    p_export.set_defaults(func=cmd_export)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(bool(getattr(args, "verbose", False)))
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        logger.warning("用户中断（Ctrl+C）")
        return 130
    except FileNotFoundError as exc:
        logger.error("%s", exc)
        return 2
    except AuthError as exc:
        logger.error("鉴权失败：%s", exc)
        return 3
    except Exception as exc:  # noqa: BLE001
        logger.exception("执行失败: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
