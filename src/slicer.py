"""FFmpeg 远程无损切片：HTTP Range Seeking、断点续传、auth_key 过期重试、可选 concat 合集。

关键约束：
- `-ss` 放在 `-i` 之前、使用 `-t <duration>`（不混用 `-to`），触发远程 MP4 Range Seeking，仅拉取目标片段；
- 子进程 env 剔除所有名称含 `proxy` 的变量，流量直连 `*.zju.edu.cn`；
- 切片前用 ffprobe 校验已存在文件（>100KB 且包含视频流）实现断点续跑；
- 若 ffmpeg 返回 401/403 / "Server returned 4xx"，自动实时刷新签名 URL 后重试，最多 2 次。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit, urlunsplit

from .api_client import StreamInfo, save_json_atomic

logger = logging.getLogger(__name__)


class SlicerError(RuntimeError):
    pass


class FFmpegNotFoundError(SlicerError):
    pass


class ClipValidationError(SlicerError):
    pass


# ---------------------------------------------------------------------------
# 环境 / 工具解析
# ---------------------------------------------------------------------------

def clean_env_for_ffmpeg(base_env: Optional[dict] = None) -> dict:
    """返回剔除全部 *PROXY* / *proxy* 变量的环境副本（HTTP_PROXY/HTTPS_PROXY/ALL_PROXY/NO_PROXY...）。"""
    env = dict(os.environ if base_env is None else base_env)
    for key in list(env.keys()):
        if "proxy" in key.lower():
            env.pop(key, None)
    return env


def redact_url(url: str) -> str:
    try:
        sp = urlsplit(url)
        q = sp.query
        if "auth_key=" in q:
            q = re.sub(r"auth_key=[^&]+", "auth_key=***", q)
        if "t=" in q:
            q = re.sub(r"(?:^|&)t=[^&]+", lambda m: ("&" if m.group(0).startswith("&") else "") + "t=***", q)
        return urlunsplit((sp.scheme, sp.netloc, sp.path, q, ""))
    except Exception:
        return "<invalid-url>"


def redact_text(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"auth_key=[^&\s\"']+", "auth_key=***", text)
    return text


def resolve_tool_path(value: str, base_dir: Path, tool_name: str) -> str:
    """解析 ffmpeg/ffprobe 可执行文件路径。

    支持：显式绝对/相对路径、PATH 命令名、项目本地 `.tools/ffmpeg/bin/<tool>[.exe]`。
    """
    raw = str(value or tool_name).strip() or tool_name
    p = Path(raw).expanduser()
    if p.is_absolute():
        if p.exists():
            return str(p)
        raise FFmpegNotFoundError(f"找不到 {tool_name}: {p}")
    if os.sep in raw or "/" in raw or "\\" in raw:
        cand = (base_dir / p).resolve()
        if cand.exists():
            return str(cand)
        raise FFmpegNotFoundError(f"找不到 {tool_name}: {cand}（配置值 {raw!r}）")
    exe = f"{tool_name}.exe" if os.name == "nt" else tool_name
    local = base_dir / ".tools" / "ffmpeg" / "bin" / exe
    if local.exists():
        return str(local)
    found = shutil.which(raw)
    if found:
        return found
    # 兼容从其它 cwd 调用：检查项目根目录 .tools
    proj_local = Path(__file__).resolve().parents[1] / ".tools" / "ffmpeg" / "bin" / exe
    if proj_local.exists():
        return str(proj_local)
    raise FFmpegNotFoundError(
        f"找不到 {tool_name}（配置值 {raw!r}）。请安装 ffmpeg 并加入 PATH，"
        "或在 config.json 的 slicer.ffmpeg / slicer.ffprobe 中填写可执行文件路径。"
    )


def resolve_ca_file(value: Any) -> Optional[str]:
    """解析 FFmpeg TLS 的 CA 证书文件。

    FFmpeg 静态构建（GnuTLS）在部分机器上不信任系统证书库中的 TrustAsia 中间证书，
    会报 `Peer certificate failed verification`。优先使用 certifi 的 Mozilla CA 包
    （requests 自带依赖），既保留证书校验又避免误用 `-tls_verify 0`。
    配置 slicer.ca_file: "auto"（默认）| 显式 PEM 路径 | "off"/"" 禁用。
    """
    if value is None:
        value = "auto"
    v = str(value).strip()
    if v.lower() in ("off", "none", "false", "0", ""):
        return None
    if v.lower() != "auto":
        p = Path(v).expanduser()
        if p.exists():
            return str(p)
        logger.warning("配置的 slicer.ca_file 不存在: %s，回退到自动探测", p)
    try:
        import certifi  # type: ignore
        p = Path(certifi.where())
        if p.exists():
            return str(p)
    except Exception:
        pass
    for cand in ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt"):
        if Path(cand).exists():
            return cand
    return None


def build_ffmpeg_headers(cfg: dict) -> str:
    auth_headers = ((cfg.get("auth") or {}).get("headers") or {})
    origin = auth_headers.get("Origin") or auth_headers.get("origin") or "https://classroom.zju.edu.cn"
    referer = auth_headers.get("Referer") or auth_headers.get("referer") or "https://classroom.zju.edu.cn/"
    ua = auth_headers.get("User-Agent") or auth_headers.get("user-agent") or (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
    )
    return f"Origin: {origin}\r\nReferer: {referer}\r\nUser-Agent: {ua}\r\n"


# ---------------------------------------------------------------------------
# ffprobe / 校验
# ---------------------------------------------------------------------------

def probe_media(path: str | os.PathLike, ffprobe_bin: str, timeout: float = 30.0) -> dict:
    """调用 ffprobe 读取本地媒体信息，失败抛 SlicerError。"""
    cmd = [ffprobe_bin, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)]
    try:
        proc = subprocess.run(
            cmd,
            env=clean_env_for_ffmpeg(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise FFmpegNotFoundError(f"找不到 ffprobe: {ffprobe_bin}") from exc
    except subprocess.TimeoutExpired as exc:
        raise SlicerError(f"ffprobe 超时: {path}") from exc
    if proc.returncode != 0:
        raise SlicerError(f"ffprobe 返回 {proc.returncode}: {redact_text((proc.stderr or '').strip())[:400]}")
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        raise SlicerError(f"ffprobe 输出无法解析: {path}") from exc
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    v0 = video_streams[0] if video_streams else {}
    a0 = audio_streams[0] if audio_streams else {}
    try:
        duration = float(fmt.get("duration") or v0.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "duration": duration,
        "size_bytes": int(fmt.get("size") or (Path(path).stat().st_size if Path(path).exists() else 0)),
        "has_video": bool(video_streams),
        "has_audio": bool(audio_streams),
        "width": int(v0.get("width") or 0),
        "height": int(v0.get("height") or 0),
        "video_codec": v0.get("codec_name") or "",
        "audio_codec": a0.get("codec_name") or "",
        "format_name": fmt.get("format_name") or "",
        "streams": streams,
    }


def is_valid_clip(path: str | os.PathLike, ffprobe_bin: str, min_size_bytes: int = 102400, probe_timeout: float = 30.0) -> tuple[bool, dict, str]:
    """目标文件存在、大小 > min_size_bytes 且 ffprobe 可见视频流即视为有效。"""
    p = Path(path)
    try:
        if not p.exists():
            return False, {}, "文件不存在"
        size = p.stat().st_size
        if size <= int(min_size_bytes):
            return False, {}, f"文件过小（{size} bytes <= {min_size_bytes}）"
        info = probe_media(p, ffprobe_bin, timeout=probe_timeout)
        if not info.get("has_video"):
            return False, info, "未检测到视频流"
        return True, info, ""
    except Exception as exc:  # noqa: BLE001
        return False, {}, str(exc)


# ---------------------------------------------------------------------------
# HTTP Range 远程切片
# ---------------------------------------------------------------------------

_AUTH_ERROR_RE = re.compile(r"(?:\b403\b|\b401\b|server returned 4\d\d|forbidden|unauthorized)", re.IGNORECASE)
_ERR_LINE_RE = re.compile(r"(?i)(error|failed|forbidden|unauthorized|timed?\s*out|timeout|invalid|no such|server returned|tls|certificate|connection|resolve|denied|broken pipe|i/o)")


def _summarize_ffmpeg_error(output: str, max_len: int = 900) -> str:
    """从 ffmpeg 输出中提取真正的错误行，避免只截到末尾的 configure 横幅。"""
    txt = redact_text(output or "")
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    picked: list[str] = []
    for ln in lines:
        # 跳过 ffmpeg 版本/构建配置等噪声行
        if ln.startswith(("ffmpeg version", "built with", "configuration:", "libav", "libsw")):
            continue
        if _ERR_LINE_RE.search(ln) or ln.startswith(("http://", "https://")):
            if ln not in picked:
                picked.append(ln)
    if picked:
        return "\n".join(picked[-8:])[-max_len:]
    meaningful = [ln for ln in lines if ln.startswith(("ffmpeg version", "built with", "configuration:", "libav", "libsw")) is False]
    return "\n".join(meaningful[-6:])[-max_len:]


def _extract_url(stream_or_url: Any) -> tuple[str, StreamInfo | None]:
    if isinstance(stream_or_url, StreamInfo):
        return stream_or_url.url, stream_or_url
    if isinstance(stream_or_url, dict):
        return str(stream_or_url.get("url") or ""), None
    return str(stream_or_url or ""), None


def build_slice_command(
    ffmpeg_bin: str,
    headers_value: str,
    start_sec: float,
    clip_duration: float,
    url: str,
    output_path: str | os.PathLike,
    ca_file: Optional[str] = None,
    rw_timeout_sec: float = 45.0,
) -> list[str]:
    # 注意：-ss 在 -i 之前 + -t（不混用 -to）才能触发快速 HTTP Range Seeking。
    # -ca_file / -rw_timeout / -headers 均为输入协议选项，必须位于 -i 之前。
    cmd: list[str] = [ffmpeg_bin, "-y", "-nostdin"]
    if ca_file:
        cmd += ["-ca_file", ca_file]
    if rw_timeout_sec and rw_timeout_sec > 0:
        # 网络读写超时（微秒），避免 CDN 连接偶发卡死时 ffmpeg 无限等待
        cmd += ["-rw_timeout", str(int(rw_timeout_sec * 1_000_000))]
    cmd += [
        "-headers", headers_value,
        "-ss", f"{float(start_sec):.3f}",
        "-t", f"{float(clip_duration):.3f}",
        "-i", url,
        "-c", "copy",
        "-movflags", "+faststart",
        "-avoid_negative_ts", "make_zero",
        str(output_path),
    ]
    return cmd


def _run_ffmpeg(cmd: list[str], env: dict, timeout: float) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        output = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
        return proc.returncode, output
    except FileNotFoundError as exc:
        raise FFmpegNotFoundError(f"找不到 ffmpeg: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise SlicerError(f"ffmpeg 执行超时（>{timeout:.0f}s）") from exc


def slice_clip(
    *,
    sub_id: str,
    course_id: str,
    start_sec: float,
    end_sec: float,
    output_path: Path,
    fresh_url_callback: Callable[[str, str], Any],
    cfg: dict,
    ffmpeg_bin: str,
    ffprobe_bin: str,
) -> dict:
    """执行单个片段的远程无损切片（含续跑检查与 auth_key 过期刷新重试）。

    fresh_url_callback(sub_id, course_id) 必须每次实时调用智云课堂 get-sub-info，返回 StreamInfo 或 URL 字符串。
    返回 dict: status='done'|'reused', info=ffprobe信息, attempts, auth_refreshed, reuse=False...
    """
    slicer_cfg = cfg.get("slicer") or {}
    min_size = int(slicer_cfg.get("min_valid_size_bytes") or 102400)
    probe_timeout = float(slicer_cfg.get("probe_timeout_sec") or 30)
    ffmpeg_timeout = float(slicer_cfg.get("timeout_sec") or 1800)
    start = float(start_sec)
    end = float(end_sec)
    duration = end - start
    if duration <= 0:
        raise SlicerError(f"非法区间：start={start} end={end}")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # 断点续跑：目标文件存在且 ffprobe 校验有效（>100KB + 视频流）则跳过
    valid, info, why = is_valid_clip(output_path, ffprobe_bin, min_size, probe_timeout)
    if valid:
        logger.info("切片跳过（已存在且有效）: %s", output_path)
        return {"status": "reused", "info": info, "attempts": 0, "auth_refreshed": False}
    if output_path.exists():
        logger.warning("已有切片文件无效（%s），将重新切片: %s", why, output_path)
        try:
            output_path.unlink()
        except Exception as exc:  # noqa: BLE001
            raise SlicerError(f"无法删除无效旧切片 {output_path}: {exc}") from exc

    tmp_path = output_path.with_name(output_path.stem + ".part.mp4")
    env = clean_env_for_ffmpeg()
    headers_value = build_ffmpeg_headers(cfg)
    ca_file = resolve_ca_file(slicer_cfg.get("ca_file", "auto"))
    rw_timeout_sec = float(slicer_cfg.get("rw_timeout_sec") or 45.0)
    max_auth_retries = 2
    last_error = ""
    last_rc = 0
    auth_refreshed = False
    current = fresh_url_callback(str(sub_id), str(course_id))
    url, _ = _extract_url(current)
    if not url:
        raise SlicerError("未获取到新鲜的视频流 URL")
    # 每次尝试的硬超时：短片段 2–4 分钟足够；长片段仍受 slicer.timeout_sec 上限约束
    per_attempt_timeout = min(float(ffmpeg_timeout), max(150.0, duration * 1.5 + 90.0))

    for attempt in range(0, max_auth_retries + 1):
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass
        cmd = build_slice_command(ffmpeg_bin, headers_value, start, duration, url, tmp_path, ca_file=ca_file, rw_timeout_sec=rw_timeout_sec)
        rc, output = _run_ffmpeg(cmd, env, per_attempt_timeout)
        last_rc = rc
        if rc == 0 and tmp_path.exists():
            valid_new, clip_info, why_new = is_valid_clip(tmp_path, ffprobe_bin, min_size, probe_timeout)
            if not valid_new:
                try:
                    tmp_path.unlink()
                except Exception:
                    pass
                raise ClipValidationError(f"ffmpeg 完成但切片校验失败: {why_new}")
            expected = duration
            actual = float(clip_info.get("duration") or 0.0)
            # 仅记录偏差（关键帧容差通常 ±5s），不因小偏差丢弃，异常时告警
            if abs(actual - expected) > max(10.0, expected * 0.15):
                logger.warning("切片时长偏差较大: 期望 %.1fs 实际 %.1fs @ %s", expected, actual, output_path)
            if not clip_info.get("has_audio"):
                logger.warning("切片 %s 未检测到音频流（可能源流或 ffmpeg 行为异常）", output_path)
            os.replace(tmp_path, output_path)
            logger.info(
                "切片完成: %s  [%dx%d, video=%s, audio=%s, %.1fs, %.2fMB, 尝试 %d 次%s]",
                output_path,
                clip_info.get("width", 0), clip_info.get("height", 0),
                clip_info.get("video_codec", "?"), clip_info.get("audio_codec", "无") or "无",
                actual, clip_info.get("size_bytes", 0) / 1048576.0, attempt + 1,
                "，已刷新 auth_key" if auth_refreshed else "",
            )
            return {"status": "done", "info": clip_info, "attempts": attempt + 1, "auth_refreshed": auth_refreshed}
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass
        last_error = output
        # 失败重试：403/401（auth_key 或 t 失效）、网络超时/断流、ffmpeg 异常退出均刷新签名 URL 后重试，最多 2 次
        if attempt < max_auth_retries:
            is_auth = bool(_AUTH_ERROR_RE.search(output))
            if is_auth:
                auth_refreshed = True
                logger.warning("ffmpeg 遇到 403/401（auth_key 或 t 签名失效，第 %d/%d 次重试），实时刷新签名 URL: sub_id=%s", attempt + 1, max_auth_retries, sub_id)
            else:
                logger.warning("ffmpeg 非零退出（rc=%s，第 %d/%d 次重试，可能是 CDN 连接卡顿/中断），刷新签名 URL 后重试: sub_id=%s 原因=%s",
                               rc, attempt + 1, max_auth_retries, sub_id, _summarize_ffmpeg_error(output, 240).replace("\n", " | "))
            time.sleep(min(1.0 + attempt, 3.0))
            current = fresh_url_callback(str(sub_id), str(course_id))
            url, _ = _extract_url(current)
            if not url:
                raise SlicerError("刷新签名 URL 失败：回调未返回 url")
            continue
        break

    raise SlicerError(f"ffmpeg 切片失败（退出码 {last_rc}）: {_summarize_ffmpeg_error(last_error)}")


# ---------------------------------------------------------------------------
# concat 合集
# ---------------------------------------------------------------------------

def concat_clips(
    *,
    clip_paths: list[Path],
    output_path: Path,
    ffmpeg_bin: str,
    ffprobe_bin: str,
    cfg: dict,
) -> dict:
    """用 ffmpeg concat demuxer + -c copy 无损拼接单节课内的多个 Demo 片段。"""
    slicer_cfg = cfg.get("slicer") or {}
    min_size = int(slicer_cfg.get("min_valid_size_bytes") or 102400)
    probe_timeout = float(slicer_cfg.get("probe_timeout_sec") or 30)
    ffmpeg_timeout = float(slicer_cfg.get("timeout_sec") or 1800)
    if len(clip_paths) < 2:
        raise SlicerError("至少需要 2 个有效片段才能生成合集")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    valid, info, why = is_valid_clip(output_path, ffprobe_bin, min_size, probe_timeout)
    if valid:
        logger.info("合集跳过（已存在且有效）: %s", output_path)
        return {"status": "reused", "info": info}

    list_path = output_path.with_suffix(".concat.txt")
    lines = []
    base = list_path.parent
    for p in clip_paths:
        rel = os.path.relpath(p, base).replace("\\", "/")
        # concat demuxer 单引号转义：'\'' 
        rel_escaped = rel.replace("'", "'\\''")
        lines.append(f"file '{rel_escaped}'")
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    tmp_path = output_path.with_name(output_path.stem + ".part.mp4")
    if tmp_path.exists():
        try:
            tmp_path.unlink()
        except Exception:
            pass
    cmd = [
        ffmpeg_bin, "-y", "-nostdin",
        "-f", "concat", "-safe", "0",
        "-i", str(list_path),
        "-c", "copy",
        "-movflags", "+faststart",
        "-avoid_negative_ts", "make_zero",
        str(tmp_path),
    ]
    rc, output = _run_ffmpeg(cmd, clean_env_for_ffmpeg(), ffmpeg_timeout)
    if rc != 0 or not tmp_path.exists():
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass
        raise SlicerError(f"ffmpeg concat 失败（退出码 {rc}）: {redact_text(output)[-800:]}")
    valid_new, cinfo, why_new = is_valid_clip(tmp_path, ffprobe_bin, min_size, probe_timeout)
    if not valid_new:
        try:
            tmp_path.unlink()
        except Exception:
            pass
        raise ClipValidationError(f"concat 合集校验失败: {why_new}")
    os.replace(tmp_path, output_path)
    try:
        list_path.unlink()
    except Exception:
        pass
    logger.info("合集完成: %s  [%dx%d, %.1fs, %.2fMB, 共 %d 段]", output_path, cinfo.get("width", 0), cinfo.get("height", 0), cinfo.get("duration", 0.0), cinfo.get("size_bytes", 0) / 1048576.0, len(clip_paths))
    return {"status": "done", "info": cinfo, "clip_count": len(clip_paths)}


# ---------------------------------------------------------------------------
# Manifest 批量切片
# ---------------------------------------------------------------------------

def _safe_target(output_dir: Path, relpath: str) -> Path:
    rel = str(relpath or "").replace("\\", "/")
    if not rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        raise SlicerError(f"非法的相对输出路径: {relpath!r}")
    target = (output_dir / rel).resolve()
    root = output_dir.resolve()
    try:
        common = os.path.commonpath([str(root), str(target)])
    except ValueError as exc:
        raise SlicerError(f"输出路径越界: {relpath!r}") from exc
    if Path(common) != root:
        raise SlicerError(f"输出路径越界（禁止写出课程输出目录）: {relpath!r}")
    return target


def slice_manifest(
    manifest_path: str | os.PathLike,
    *,
    cfg: dict,
    base_dir: Path,
    fresh_url_callback: Callable[[str, str], Any],
    workers: int = 2,
    concat: bool = False,
    include_suspect: bool = False,
    sub_id_filter: Optional[str] = None,
    ffmpeg_bin: str,
    ffprobe_bin: str,
) -> dict:
    """按 manifest.json 批量切片；实时刷新 URL；断点续跑；可选 concat。会就地更新并保存 manifest。"""
    mp = Path(manifest_path).expanduser().resolve()
    if not mp.exists():
        raise SlicerError(f"manifest 不存在: {mp}")
    with open(mp, "r", encoding="utf-8") as f:
        manifest = json.load(f)
    output_dir = mp.parent
    lessons = manifest.get("lessons")
    if not isinstance(lessons, list):
        raise SlicerError("manifest.json 结构异常：缺少 lessons 列表")

    out_cfg = cfg.get("output") or {}
    clips_template = out_cfg.get("clips_dir_template") or "clips/{sub_id}"
    auto_suspect = bool((manifest.get("config") or {}).get("suspect_auto_slice", False))
    if not auto_suspect:
        auto_suspect = bool(((cfg.get("detector") or {}).get("suspect") or {}).get("auto_slice", False))
    allow_suspect = bool(include_suspect or auto_suspect)
    workers = max(1, int(workers or 2))

    # 汇总待切片任务；支持用户手动删改 JSON 后再切
    tasks: list[dict] = []
    skipped_suspect: list[str] = []
    skipped_manual: list[str] = []
    prep_errors: list[str] = []
    for lesson in lessons:
        if not isinstance(lesson, dict):
            continue
        sub_id = str(lesson.get("sub_id") or "")
        course_id = str(lesson.get("course_id") or manifest.get("course_id") or "")
        if not sub_id or not course_id:
            continue
        if sub_id_filter and sub_id != str(sub_id_filter):
            continue
        intervals = lesson.get("intervals") or []
        for pos, it in enumerate(intervals, 1):
            if not isinstance(it, dict):
                continue
            if it.get("skip") is True or it.get("enabled") is False or it.get("deleted") is True:
                skipped_manual.append(str(it.get("id") or f"{sub_id}_{pos:02d}"))
                continue
            src = str(it.get("source") or it.get("type") or "visual")
            if src == "subtitle_suspect" and not allow_suspect:
                skipped_suspect.append(str(it.get("id") or f"{sub_id}_{pos:02d}"))
                continue
            try:
                start = float(it.get("start_sec"))
                end = float(it.get("end_sec"))
            except (TypeError, ValueError):
                prep_errors.append(f"{sub_id} 片段 {pos}: start_sec/end_sec 非法")
                continue
            if end <= start:
                prep_errors.append(f"{sub_id} 片段 {pos}: end_sec <= start_sec")
                continue
            idx_val = it.get("index")
            try:
                idx_int = int(idx_val) if idx_val is not None else pos
            except (TypeError, ValueError):
                idx_int = pos
            clip_rel = str(it.get("clip_relpath") or "").replace("\\", "/").strip()
            if not clip_rel:
                slug = str(it.get("slug") or it.get("label") or "demo")
                slug = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", slug).strip("_-") or "demo"
                clip_dir = clips_template.format(sub_id=sub_id, course_id=course_id, index=idx_int)
                clip_rel = f"{clip_dir}/{idx_int:02d}_{slug}.mp4"
                it["clip_relpath"] = clip_rel
            try:
                target = _safe_target(output_dir, clip_rel)
            except SlicerError as exc:
                prep_errors.append(f"{sub_id} 片段 {idx_int:02d}: {exc}")
                continue
            tasks.append({
                "lesson": lesson, "interval": it, "sub_id": sub_id, "course_id": course_id,
                "start_sec": start, "end_sec": end, "clip_relpath": clip_rel,
                "output_path": target, "order": (idx_int, pos),
            })

    # 去重相同输出路径（用户可能误改 JSON 导致两个片段写同一文件）
    seen_paths = set()
    unique_tasks: list[dict] = []
    for t in tasks:
        key = str(t["output_path"]).lower()
        if key in seen_paths:
            prep_errors.append(f"{t['sub_id']} 片段 {t['order'][0]:02d}: clip_relpath 与其它片段重复，已跳过")
            continue
        seen_paths.add(key)
        unique_tasks.append(t)
    tasks = unique_tasks

    logger.info("切片计划：%d 个片段，workers=%d，include_suspect=%s，concat=%s；跳过 suspect %d 个，手动跳过 %d 个", len(tasks), workers, allow_suspect, concat, len(skipped_suspect), len(skipped_manual))

    save_manifest_now = lambda: save_json_atomic(mp, manifest)

    def run_one(task: dict) -> dict:
        it = task["interval"]
        try:
            res = slice_clip(
                sub_id=task["sub_id"], course_id=task["course_id"],
                start_sec=task["start_sec"], end_sec=task["end_sec"],
                output_path=task["output_path"], fresh_url_callback=fresh_url_callback,
                cfg=cfg, ffmpeg_bin=ffmpeg_bin, ffprobe_bin=ffprobe_bin,
            )
            return {"task": task, "ok": True, "result": res}
        except Exception as exc:  # noqa: BLE001
            return {"task": task, "ok": False, "error": str(exc)}

    results: list[dict] = []
    if tasks:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            future_map = {ex.submit(run_one, t): t for t in tasks}
            for fut in as_completed(future_map):
                task = future_map[fut]
                try:
                    out = fut.result()
                except Exception as exc:  # noqa: BLE001
                    out = {"task": task, "ok": False, "error": str(exc)}
                results.append(out)
                results.sort(key=lambda r: (r["task"]["sub_id"], r["task"]["order"]))
                it = task["interval"]
                if out["ok"]:
                    res = out["result"]
                    it["clip_status"] = "done"
                    it["clip_error"] = None
                    it["clip_reused"] = (res.get("status") == "reused")
                    info = res.get("info") or {}
                    it["clip_info"] = {
                        "duration": info.get("duration"),
                        "width": info.get("width"),
                        "height": info.get("height"),
                        "video_codec": info.get("video_codec"),
                        "audio_codec": info.get("audio_codec"),
                        "size_bytes": info.get("size_bytes"),
                        "attempts": res.get("attempts", 0),
                        "auth_refreshed": bool(res.get("auth_refreshed", False)),
                    }
                    it["clip_duration_sec"] = round(task["end_sec"] - task["start_sec"], 3)
                else:
                    it["clip_status"] = "failed"
                    it["clip_error"] = str(out.get("error") or "unknown error")[:600]
                try:
                    save_manifest_now()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("保存 manifest 进度失败: %s", exc)

    done_n = sum(1 for r in results if r["ok"])
    reused_n = sum(1 for r in results if r["ok"] and r["result"].get("status") == "reused")
    failed_n = len(results) - done_n
    total_tasks = len(tasks)

    # 可选 concat：按课次把已切好的多个片段无损拼成合集
    concat_summary: list[dict] = []
    if concat:
        for lesson in lessons:
            if not isinstance(lesson, dict):
                continue
            sid = str(lesson.get("sub_id") or "")
            if not sid or (sub_id_filter and sid != str(sub_id_filter)):
                continue
            clips: list[Path] = []
            for it in lesson.get("intervals") or []:
                if not isinstance(it, dict):
                    continue
                src = str(it.get("source") or it.get("type") or "visual")
                if src == "subtitle_suspect" and not allow_suspect:
                    continue
                if it.get("clip_status") != "done":
                    continue
                rel = str(it.get("clip_relpath") or "").replace("\\", "/").strip()
                if not rel:
                    continue
                try:
                    p = _safe_target(output_dir, rel)
                except SlicerError:
                    continue
                if p.exists():
                    clips.append(p)
            if len(clips) < 2:
                if len(clips) == 1:
                    logger.info("sub_id=%s 仅有 1 个有效片段，跳过 concat 合集", sid)
                continue
            # 合集放在该课次首个片段的目录（默认 clips/<sub_id>/）
            first_rel = None
            for it in lesson.get("intervals") or []:
                if isinstance(it, dict) and it.get("clip_status") == "done" and it.get("clip_relpath"):
                    first_rel = str(it["clip_relpath"]).replace("\\", "/")
                    break
            parent_rel = str(Path(first_rel).parent).replace("\\", "/") if first_rel and "/" in first_rel else ""
            concat_rel = f"{parent_rel}/concat_sub_{sid}.mp4" if parent_rel else f"concat_sub_{sid}.mp4"
            concat_path = _safe_target(output_dir, concat_rel)
            try:
                cres = concat_clips(clip_paths=clips, output_path=concat_path, ffmpeg_bin=ffmpeg_bin, ffprobe_bin=ffprobe_bin, cfg=cfg)
                lesson["concat_relpath"] = concat_rel
                lesson["concat_status"] = "done"
                lesson["concat_error"] = None
                lesson["concat_info"] = {
                    "clip_count": len(clips),
                    "duration": (cres.get("info") or {}).get("duration"),
                    "width": (cres.get("info") or {}).get("width"),
                    "height": (cres.get("info") or {}).get("height"),
                    "size_bytes": (cres.get("info") or {}).get("size_bytes"),
                    "reused": cres.get("status") == "reused",
                }
                concat_summary.append({"sub_id": sid, "concat_relpath": concat_rel, "status": "done", "clip_count": len(clips)})
                logger.info("sub_id=%s 合集已生成: %s（%d 段）", sid, concat_rel, len(clips))
            except Exception as exc:  # noqa: BLE001
                lesson["concat_status"] = "failed"
                lesson["concat_error"] = str(exc)[:600]
                concat_summary.append({"sub_id": sid, "concat_relpath": concat_rel, "status": "failed", "error": str(exc)[:300]})
                logger.error("sub_id=%s concat 合集失败: %s", sid, exc)

    save_manifest_now()
    summary = {
        "manifest_path": str(mp),
        "total_tasks": total_tasks,
        "done": done_n,
        "reused": reused_n,
        "newly_sliced": done_n - reused_n,
        "failed": failed_n,
        "skipped_suspect": len(skipped_suspect),
        "skipped_manual": len(skipped_manual),
        "prep_errors": prep_errors,
        "concat": concat_summary,
        "failed_items": [
            {"sub_id": r["task"]["sub_id"], "clip_relpath": r["task"]["clip_relpath"], "error": r.get("error", "")[:300]}
            for r in results if not r["ok"]
        ],
    }
    return summary
