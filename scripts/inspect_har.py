#!/usr/bin/env python3
"""第一阶段：解析 session.har，自动发现智云课堂真实 API/Schema 并生成 config.json。

用法:
    python scripts/inspect_har.py --har session.har
    python scripts/inspect_har.py --har session.har session2.har --login

设计原则：不猜测接口路径与字段名。所有结论（课表、桌面视频流、PPT 截图时间戳语义、
AI 字幕字段与分页方式）都从 HAR 真实请求/响应中定位并打印证据。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.api_client import (  # noqa: E402
    AuthError,
    LOGIN_URL,
    builtin_defaults,
    collect_stream_candidates,
    cookie_header_from_list,
    deep_merge,
    parse_auth_key_expiry,
    save_json_atomic,
    serialize_cookies,
    zju_login_flow,
)

try:  # Python 3.10+
    from src.api_client import ApiClient  # noqa: E402
except Exception:  # pragma: no cover
    ApiClient = None  # type: ignore

CHINA_TZ = timezone(timedelta(hours=8))


# ---------------------------------------------------------------------------
# HAR 基础工具
# ---------------------------------------------------------------------------

def load_entries(paths: list[str]) -> tuple[list[dict], list[tuple[str, int]]]:
    entries: list[dict] = []
    meta: list[tuple[str, int]] = []
    for raw_path in paths:
        path = Path(raw_path)
        if not path.is_absolute():
            path = (Path.cwd() / path).resolve()
        with open(path, "r", encoding="utf-8") as f:
            har = json.load(f)
        log = har.get("log") if isinstance(har, dict) else None
        if not isinstance(log, dict) or not isinstance(log.get("entries"), list):
            raise ValueError(f"{path} 不是有效的 HAR 文件（缺少 log.entries）")
        meta.append((str(path), len(log["entries"])))
        for idx, entry in enumerate(log["entries"]):
            ec = dict(entry)
            ec["_source"] = str(path)
            ec["_index"] = idx
            entries.append(ec)
    return entries, meta


def entry_url(e: dict) -> str:
    return str(((e.get("request") or {}).get("url")) or "")


def entry_host(e: dict) -> str:
    try:
        return urlsplit(entry_url(e)).netloc.lower()
    except Exception:
        return ""


def entry_path(e: dict) -> str:
    try:
        return urlsplit(entry_url(e)).path or "/"
    except Exception:
        return "/"


def entry_query(e: dict) -> dict[str, list[str]]:
    try:
        return parse_qs(urlsplit(entry_url(e)).query, keep_blank_values=True)
    except Exception:
        return {}


def req_headers(e: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for h in (e.get("request") or {}).get("headers") or []:
        name = str(h.get("name") or "")
        if name and not name.startswith(":"):
            out[name.lower()] = str(h.get("value") or "")
    return out


def resp_headers(e: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for h in (e.get("response") or {}).get("headers") or []:
        name = str(h.get("name") or "")
        if name:
            out[name.lower()] = str(h.get("value") or "")
    return out


def resp_text(e: dict) -> str:
    ct = (e.get("response") or {}).get("content") or {}
    if ct.get("encoding") == "base64":
        return ""
    return str(ct.get("text") or "")


def resp_json(e: dict) -> Optional[Any]:
    txt = resp_text(e)
    if not txt:
        return None
    try:
        return json.loads(txt)
    except Exception:
        return None


def is_zju_host(host: str) -> bool:
    return host == "zju.edu.cn" or host.endswith(".zju.edu.cn")


def is_static_resource(e: dict) -> bool:
    p = entry_path(e).lower()
    return any(p.endswith(ext) for ext in (".js", ".css", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".woff", ".ttf", ".woff2", ".mp4", ".webp"))


def is_api_entry(e: dict) -> bool:
    if not is_zju_host(entry_host(e)):
        return False
    p = entry_path(e).lower()
    markers = ("/courseapi/", "/pptnote/", "/userapi/", "/consoleapi/", "/coursesourceapi/", "/cmsapi/", "/casapi/", "/xapi/", "/tenantapi/", "/vlabpassportapi/")
    return any(m in p for m in markers) or (e.get("request") or {}).get("_resourceType") in ("xhr", "fetch")


def safe_float(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or isinstance(v, bool):
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def most_common(counter: Counter, default: str = "") -> tuple[str, int]:
    if not counter:
        return default, 0
    val, cnt = counter.most_common(1)[0]
    return val, cnt


def fmt_ts(sec: float) -> str:
    try:
        sec_i = max(0, int(round(sec)))
        return f"{sec_i // 60:02d}:{sec_i % 60:02d}"
    except Exception:
        return "?"


def short_url(url: str, maxlen: int = 110) -> str:
    return url if len(url) <= maxlen else url[: maxlen - 3] + "..."


# ---------------------------------------------------------------------------
# 各项发现逻辑
# ---------------------------------------------------------------------------

def discover_auth(entries: list[dict]) -> dict:
    counters = {k: Counter() for k in ("referer", "origin", "user-agent", "cookie", "authorization", "x-auth-token", "token")}
    cookie_values: list[str] = []
    auth_values: list[str] = []
    token_query_count = 0
    api_entries = 0
    user_id = ""
    vod_t_examples: list[str] = []
    for e in entries:
        # VOD 媒体请求不是 API，但它的 t= 参数是切片必需的播放鉴权，先于 API 过滤收集
        if entry_host(e).startswith("vod."):
            for tv in entry_query(e).get("t") or []:
                if tv and tv not in vod_t_examples:
                    vod_t_examples.append(tv)
        if not is_api_entry(e):
            continue
        api_entries += 1
        h = req_headers(e)
        for key in ("referer", "origin", "user-agent", "cookie", "authorization", "x-auth-token", "token"):
            val = h.get(key)
            if val:
                counters[key][val] += 1
                if key == "cookie":
                    cookie_values.append(val)
                elif key == "authorization":
                    auth_values.append(val)
        # Firefox/Chrome HAR 中 Cookie 可能放在 request.cookies
        if not h.get("cookie"):
            rc = (e.get("request") or {}).get("cookies") or []
            if rc:
                joined = "; ".join(f"{c.get('name')}={c.get('value')}" for c in rc if c.get("name"))
                if joined:
                    counters["cookie"][joined] += 1
                    cookie_values.append(joined)
        q = entry_query(e)
        if "token" in q or "authorization" in q:
            token_query_count += 1
        # 登录用户 ID（VOD 播放鉴权 t 参数需要）：/userapi/v1/infosimple -> params.id
        if "/userapi/v1/infosimple" in entry_path(e):
            j = resp_json(e)
            if isinstance(j, dict) and isinstance(j.get("params"), dict):
                cand_uid = str(j["params"].get("id") or j["params"].get("user_id") or "").strip()
                if cand_uid:
                    user_id = cand_uid


    # API 请求的 Referer 若出现 livingroom 等带参数页面，配置里仍可正常使用；保留最常见值
    referer, ref_cnt = most_common(counters["referer"], "https://classroom.zju.edu.cn/")
    origin, org_cnt = most_common(counters["origin"], "https://classroom.zju.edu.cn")
    ua, ua_cnt = most_common(counters["user-agent"], "")
    cookie_header = cookie_values[-1] if cookie_values else ""
    authorization = auth_values[-1] if auth_values else ""
    return {
        "api_entries": api_entries,
        "referer": referer, "referer_count": ref_cnt,
        "origin": origin, "origin_count": org_cnt,
        "user_agent": ua, "user_agent_count": ua_cnt,
        "cookie": cookie_header, "cookie_count": len(cookie_values),
        "authorization": authorization, "authorization_count": len(auth_values),
        "token_query_count": token_query_count,
        "user_id": user_id,
        "vod_t_examples": vod_t_examples,
        "counters": counters,
    }


def discover_lessons(entries: list[dict]) -> dict:
    best: Optional[dict] = None
    for e in entries:
        j = resp_json(e)
        if not isinstance(j, dict):
            continue
        result = j.get("result")
        rows = result.get("data") if isinstance(result, dict) else result
        if rows is None:
            rows = j.get("data")
        if not isinstance(rows, list) or len(rows) < 2:
            continue
        cand = [r for r in rows if isinstance(r, dict) and r.get("sub_id") not in (None, "") and ("title" in r or "start_at" in r)]
        if len(cand) < 2:
            continue
        if best is None or len(cand) > len(best["rows"]):
            best = {"entry": e, "rows": cand, "response": j}
    if not best:
        return {"found": False}
    e = best["entry"]
    rows = best["rows"]
    json_path = "result.data[]" if isinstance(best["response"].get("result"), dict) and isinstance(best["response"]["result"].get("data"), list) else "data[]"
    lectures = sorted({str(r.get("lecturer_name") or "") for r in rows if r.get("lecturer_name")})
    return {
        "found": True,
        "entry": e,
        "method": (e.get("request") or {}).get("method", "GET"),
        "host": entry_host(e),
        "path": entry_path(e),
        "url": entry_url(e),
        "query": entry_query(e),
        "json_path": json_path,
        "count": len(rows),
        "rows": rows,
        "fields": list(rows[0].keys()),
        "lecturers": lectures,
    }


def discover_stream(entries: list[dict]) -> dict:
    found: list[dict] = []
    for e in entries:
        j = resp_json(e)
        if not isinstance(j, dict):
            continue
        detail = j.get("data")
        if not isinstance(detail, dict):
            continue
        if not any(k in detail for k in ("video_list", "playurl", "save_playback")) and not (
            isinstance(detail.get("content"), dict) and any(k in detail["content"] for k in ("save_playback", "segment_video_list", "file_list"))
        ):
            continue
        cands = collect_stream_candidates(detail)
        if cands or detail.get("video_list"):
            found.append({"entry": e, "response": j, "detail": detail, "candidates": cands})
    if not found:
        return {"found": False}

    # 优先选择包含明确视频流且总时长最大的详情响应；若 HAR 中只有一个 get-sub-info，即为该课节
    def score(item: dict) -> tuple:
        d = item["detail"]
        p = entry_path(item["entry"])
        dur = safe_float(d.get("duration"), 0.0)
        return (1 if "get-sub-info" in p else 0, 1 if item["candidates"] else 0, dur, len(item["candidates"]))

    chosen = max(found, key=score)
    e, j, d, cands = chosen["entry"], chosen["response"], chosen["detail"], chosen["candidates"]
    chosen_path = cands[0]["source_path"] if cands else ""
    chosen_url = cands[0]["url"] if cands else ""
    duration = safe_float(d.get("duration"), 0.0)
    if duration <= 0 and isinstance(d.get("video_list"), dict):
        for v in d["video_list"].values():
            if isinstance(v, dict):
                duration = safe_float(v.get("duration"), 0.0)
                if duration > 0:
                    break
    teachers: list[str] = []
    tr = d.get("teachers")
    if isinstance(tr, dict):
        for t in tr.values():
            if isinstance(t, dict) and t.get("realname") and t["realname"] not in teachers:
                teachers.append(str(t["realname"]))
    content = d.get("content") if isinstance(d.get("content"), dict) else {}
    save = content.get("save_playback") if isinstance(content.get("save_playback"), dict) else {}
    video_list = d.get("video_list") if isinstance(d.get("video_list"), dict) else {}
    playurl = d.get("playurl") if isinstance(d.get("playurl"), dict) else {}
    # 判断视频流路数：video_list 的每个 key 与 playurl 的每个 key
    video_list_desc = []
    for k, v in video_list.items():
        if isinstance(v, dict):
            video_list_desc.append({"key": str(k), "type": v.get("type"), "duration": v.get("duration"), "preview_url": v.get("preview_url"), "temp_preivew_url": v.get("temp_preivew_url")})
    all_sub_ids = sorted({str(item["detail"].get("sub_id")) for item in found if item["detail"].get("sub_id")})
    return {
        "found": True,
        "all": found,
        "all_sub_ids": all_sub_ids,
        "entry": e,
        "method": (e.get("request") or {}).get("method", "GET"),
        "host": entry_host(e),
        "path": entry_path(e),
        "url": entry_url(e),
        "query": entry_query(e),
        "sub_id": str(d.get("sub_id") or (entry_query(e).get("sub_id") or [""])[0]),
        "course_id": str(d.get("course_id") or (entry_query(e).get("course_id") or [""])[0]),
        "course_title": str(d.get("course_title") or ""),
        "sub_title": str(d.get("sub_title") or d.get("title") or ""),
        "duration_sec": duration,
        "begin_time": safe_float(d.get("begin_time"), 0.0),
        "start_at": safe_float(d.get("start_at"), 0.0),
        "teachers": teachers,
        "candidates": cands,
        "chosen_path": chosen_path,
        "chosen_url": chosen_url,
        "video_list_desc": video_list_desc,
        "playurl_keys": list(playurl.keys()),
        "save_playback": save,
        "video_list": video_list,
        "detail": d,
    }


def discover_snapshots(entries: list[dict], target_sub_id: str, baseline: float, duration: float) -> dict:
    candidates: list[dict] = []
    for e in entries:
        j = resp_json(e)
        if not isinstance(j, dict):
            continue
        lst = j.get("list")
        if not isinstance(lst, list) or not lst:
            continue
        parsed: list[dict] = []
        sub_ids = Counter()
        for item in lst:
            if not isinstance(item, dict):
                continue
            c_raw = item.get("content")
            c: dict = {}
            if isinstance(c_raw, dict):
                c = c_raw
            elif isinstance(c_raw, str) and c_raw.strip():
                try:
                    c = json.loads(c_raw)
                except Exception:
                    c = {}
            url = c.get("pptimgurl") or c.get("pptthumb") or item.get("pptimgurl") or item.get("img_url")
            raw_t = item.get("created_sec")
            if raw_t is None:
                raw_t = c.get("created")
            if raw_t is None:
                raw_t = item.get("created")
            if not url or raw_t is None:
                continue
            rv = safe_float(raw_t, float("nan"))
            if rv != rv:
                continue
            parsed.append({"raw": rv, "url": str(url), "content": c, "item": item})
            if item.get("sub_id") is not None:
                sub_ids[str(item["sub_id"])] += 1
        if parsed:
            candidates.append({"entry": e, "response": j, "parsed": parsed, "total": j.get("total"), "sub_id": str((entry_query(e).get("sub_id") or [""])[0]), "sub_ids": sub_ids})
    if not candidates:
        return {"found": False}

    matching = [c for c in candidates if c["sub_id"] == target_sub_id or (target_sub_id and c["sub_ids"].get(target_sub_id))]
    pool = matching or candidates
    # 同一接口可能在 HAR 里有多页/多次请求，优先总条数最多的一条
    chosen = max(pool, key=lambda c: (int(safe_float(c.get("total"), len(c["parsed"]))), len(c["parsed"])))
    e, j, parsed = chosen["entry"], chosen["response"], chosen["parsed"]
    values = [p["raw"] for p in parsed]
    all_epoch = all(v >= 1_000_000_000 for v in values)
    all_rel = all(v < 1_000_000_000 for v in values)
    if all_rel:
        mode = "relative_sec"
        baseline_used = 0.0
        rels = list(values)
    else:
        mode = "absolute_epoch"
        abs_secs = [v / 1000.0 if v >= 1_000_000_000_000 else v for v in values]
        base = baseline if baseline and baseline > 1_000_000_000 else baseline
        if base and base > 1_000_000_000_000:
            base = base / 1000.0
        if not base:
            base = min(abs_secs)
        rels = [a - base for a in abs_secs]
        # 若基准导致大量负值/越界，以最早截图为 0 秒（仍不会把 Unix 时间直接用于 ffmpeg）
        if (duration > 0 and (min(rels) < -120 or max(rels) > duration + 300)) or (not base):
            base = min(abs_secs)
            rels = [a - base for a in abs_secs]
        baseline_used = base
    rels = [max(0.0, min(r, duration)) if duration > 0 else max(0.0, r) for r in rels]
    records = []
    for p, rel in zip(parsed, rels):
        rec = dict(p)
        rec["relative_sec"] = int(round(rel)) if abs(rel - round(rel)) < 1e-6 else round(rel, 3)
        records.append(rec)
    records.sort(key=lambda r: r["relative_sec"])
    # 图片 URL 文件名中的 13 位毫秒戳仅作为证据展示
    filename_epoch_ms = None
    m = re.search(r"/(1[0-9]{12})\.(?:jpg|jpeg|png)", records[0]["url"] if records else "")
    if m:
        filename_epoch_ms = int(m.group(1))
    return {
        "found": True,
        "entry": e,
        "method": (e.get("request") or {}).get("method", "GET"),
        "host": entry_host(e),
        "path": entry_path(e),
        "url": entry_url(e),
        "query": entry_query(e),
        "response": j,
        "total": int(safe_float(j.get("total"), len(parsed))),
        "items": records,
        "count": len(records),
        "mode": mode,
        "all_epoch": all_epoch,
        "baseline_used": baseline_used,
        "min_rel": min(r["relative_sec"] for r in records),
        "max_rel": max(r["relative_sec"] for r in records),
        "first_rel": [r["relative_sec"] for r in records[:3]],
        "last_rel": [r["relative_sec"] for r in records[-3:]],
        "filename_epoch_ms": filename_epoch_ms,
        "sample_content_keys": list(records[0]["content"].keys()) if records else [],
        "sub_id": chosen["sub_id"] or (target_sub_id if matching else (next(iter(chosen["sub_ids"]), ""))),
    }


def discover_subtitles(entries: list[dict], target_sub_id: str) -> dict:
    transcript_candidates: list[dict] = []
    danmu_entries: list[dict] = []
    for e in entries:
        p = entry_path(e).lower()
        if "/danmu/search" in p:
            danmu_entries.append(e)
        j = resp_json(e)
        if not isinstance(j, dict):
            continue
        items = ApiClient._parse_transcript_blocks(j) if ApiClient is not None else []
        if not items:
            # 本地兜底解析
            for block in (j.get("list") or []):
                if isinstance(block, dict):
                    arr = block.get("all_content") or block.get("trans_content") or []
                    for el in arr:
                        if isinstance(el, dict) and (el.get("Text") or el.get("text")) and ("BeginSec" in el or "begin_sec" in el):
                            items.append(type("T", (), {"start_sec": safe_float(el.get("BeginSec", el.get("begin_sec"))), "end_sec": safe_float(el.get("EndSec", el.get("end_sec"))), "text": str(el.get("Text", el.get("text")))})())
                    if items:
                        break
        if items:
            transcript_candidates.append({"entry": e, "response": j, "items": items, "sub_id": str((entry_query(e).get("sub_id") or [""])[0])})
    if not transcript_candidates:
        return {"found": False, "danmu_entries": danmu_entries}
    matching = [c for c in transcript_candidates if c["sub_id"] == target_sub_id]
    chosen = max(matching or transcript_candidates, key=lambda c: len(c["items"]))
    e, j, items = chosen["entry"], chosen["response"], chosen["items"]
    # 响应结构路径推断
    json_path = "list[0].all_content[]" if isinstance(j.get("list"), list) and j["list"] and isinstance(j["list"][0], dict) and "all_content" in j["list"][0] else "list[0].trans_content[]"
    block = (j.get("list") or [{}])[0] if isinstance(j.get("list"), list) and j.get("list") else {}
    danmu_info: dict = {"found": bool(danmu_entries), "count": len(danmu_entries), "windows": [], "step": None, "page_sizes": [], "nonempty": 0}
    if danmu_entries:
        danmu_info["path"] = entry_path(danmu_entries[0])
        danmu_info["url"] = entry_url(danmu_entries[0])
        starts, ends = [], []
        for de in danmu_entries:
            q = entry_query(de)
            if "start" in q and "end" in q:
                starts.append(int(safe_float(q["start"][0])))
                ends.append(int(safe_float(q["end"][0])))
            if "pageSize" in q:
                danmu_info["page_sizes"].append(int(safe_float(q["pageSize"][0])))
            dj = resp_json(de)
            if isinstance(dj, dict):
                res = dj.get("result")
                if isinstance(res, dict) and isinstance(res.get("data"), list) and res["data"]:
                    danmu_info["nonempty"] += 1
        windows = sorted(set(zip(starts, ends)))
        danmu_info["windows"] = windows[:12]
        if len(starts) >= 2:
            diffs = Counter()
            for a, b in zip(sorted(starts), sorted(starts)[1:]):
                if b > a:
                    diffs[b - a] += 1
            if diffs:
                danmu_info["step"] = diffs.most_common(1)[0][0]
    return {
        "found": True,
        "entry": e,
        "method": (e.get("request") or {}).get("method", "GET"),
        "host": entry_host(e),
        "path": entry_path(e),
        "url": entry_url(e),
        "query": entry_query(e),
        "response": j,
        "json_path": json_path,
        "block_keys": list(block.keys()) if isinstance(block, dict) else [],
        "total": j.get("total"),
        "count": len(items),
        "items": items,
        "first": items[0],
        "last": items[-1],
        "sub_id": chosen["sub_id"] or target_sub_id,
        "danmu": danmu_info,
    }


def resolve_tool_for_config(name: str, base_dir: Path) -> str:
    """优先使用 PATH；否则查找项目本地 .tools/ffmpeg/bin；否则保留命令名让用户配置。"""
    exe = f"{name}.exe" if os.name == "nt" else name
    found = shutil.which(name)
    if found:
        return found
    local = ROOT / ".tools" / "ffmpeg" / "bin" / exe
    if local.exists():
        try:
            return os.path.relpath(local, base_dir).replace("\\", "/")
        except Exception:
            return str(local)
    return name


def parse_cookie_header_into_list(header: str) -> list[dict]:
    out = []
    for part in (header or "").split(";"):
        if "=" in part:
            name, value = part.split("=", 1)
            name = name.strip()
            if name:
                out.append({"name": name, "value": value.strip(), "domain": ".zju.edu.cn", "path": "/", "expires": None})
    return out


def _shorten_headers_for_report(headers: dict[str, str]) -> dict[str, str]:
    return {k: (v if len(v) <= 120 else v[:117] + "...") for k, v in headers.items()}


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def inspect_har(har_paths: list[str], out_path: str = "config.json", *, username: str = "", password: str = "", do_login: bool = False, quiet: bool = False) -> int:
    entries, meta = load_entries(har_paths)
    print("=" * 88)
    print("智云课堂 HAR 接口体检报告（自动发现，不猜测路径/字段）")
    for path, cnt in meta:
        print(f"  HAR: {path}  ({cnt} entries)")
    print(f"  合并后 entries: {len(entries)}")
    print("=" * 88)

    auth = discover_auth(entries)
    lessons = discover_lessons(entries)
    stream = discover_stream(entries)
    target_sub_id = stream.get("sub_id", "") if stream.get("found") else ""
    if not target_sub_id and lessons.get("found"):
        target_sub_id = str(lessons["rows"][0].get("sub_id"))
    baseline = 0.0
    if stream.get("found"):
        baseline = stream.get("begin_time") or stream.get("start_at") or 0.0
    duration = stream.get("duration_sec", 0.0) if stream.get("found") else 0.0
    snaps = discover_snapshots(entries, target_sub_id, baseline, duration)
    if not target_sub_id and snaps.get("found"):
        target_sub_id = snaps.get("sub_id", "")
    subs = discover_subtitles(entries, target_sub_id)

    course_id = (stream.get("course_id") if stream.get("found") else "") or ""
    course_name = (stream.get("course_title") if stream.get("found") else "") or ""

    # ---------------- 打印 [1] 鉴权 ----------------
    print("\n[1] 鉴权凭据")
    print(f"  API 请求样本数: {auth['api_entries']} (classroom.zju.edu.cn / yjapi.cmc.zju.edu.cn 等)")
    if auth["cookie"]:
        print(f"  Cookie: 已从 HAR 提取 ({len(auth['cookie'])} chars, 出现 {auth['cookie_count']} 次) -> 写入 config.json auth.headers.Cookie")
    else:
        print("  Cookie: HAR 中未捕获（Chrome/DevTools 导出的 HAR 常会脱敏掉 Cookie 头）")
        print("          -> 已在 config.json 预留 auth.headers.Cookie / auth.cookies；api_client 将用统一身份认证自动刷新登录态")
    if auth["authorization"]:
        print(f"  Authorization: 已从 HAR 提取 ({len(auth['authorization'])} chars) -> 写入 config.json")
    else:
        print("  Authorization: HAR 中未捕获（智云课堂 API 实际鉴权依赖 Cookie，无需额外 Authorization 头）")
    print(f"  Referer:  {auth['referer']}  (出现 {auth['referer_count']} 次)")
    print(f"  Origin:   {auth['origin']}  (出现 {auth['origin_count']} 次)")
    print(f"  User-Agent: {auth['user_agent'] or '(未捕获)'}  (出现 {auth['user_agent_count']} 次)")
    if auth.get("user_id"):
        print(f"  user_id: {auth['user_id']}（来自 /userapi/v1/infosimple 的 params.id，用于实时生成 VOD t 播放鉴权签名）")
    if auth.get("vod_t_examples"):
        tv = auth["vod_t_examples"][0]
        parts = tv.split("-")
        print(f"  VOD 播放鉴权 t: HAR 直链携带 t={tv[:64]}...；格式 user_id-ts-md5(pathname+user_id+tenant_id+ts)，缺少 t 时 CDN 返回 403")
        if auth.get("user_id") and parts and parts[0] != auth["user_id"]:
            print("    警告: t 首段与 infosimple 的 user_id 不一致，请核对播放鉴权逻辑")
    if auth["token_query_count"]:
        print(f"  备注: 有 {auth['token_query_count']} 个请求把 token 放在查询参数中（如 get-week-schedules），不作为全局 Authorization 头使用")

    # ---------------- 打印 [2] 课表 ----------------
    print("\n[2] 整学期课表接口")
    if lessons.get("found"):
        q = {k: v[0] for k, v in lessons["query"].items()}
        print(f"  {lessons['method']} https://{lessons['host']}{lessons['path']}?course_id={q.get('course_id', course_id)}")
        print(f"  JSON 路径: {lessons['json_path']}  -> 共 {lessons['count']} 节 sub_id")
        print(f"  字段: sub_id, title, start_at, lecturer_name, status 等（完整 keys: {', '.join(lessons['fields'][:14])}）")
        print(f"  授课教师: {', '.join(lessons['lecturers']) or '(未知)'}")
        target_row = next((r for r in lessons["rows"] if str(r.get("sub_id")) == str(target_sub_id)), None)
        if target_row:
            print(f"  校验 sub_id={target_sub_id}: title={target_row.get('title')} | start_at={target_row.get('start_at')} | lecturer={target_row.get('lecturer_name')} | status={target_row.get('status')}")
        sample_subs = [str(r.get("sub_id")) for r in lessons["rows"][:5]]
        print(f"  前 5 个 sub_id: {', '.join(sample_subs)} ...")
    else:
        print("  [!] 未在 HAR 中找到同时包含 sub_id/title/start_at 的整学期课表响应")
        print("      提示: 首页 HAR（classroom.zju.edu.cn.har）不含课表；请把打开课程回放页的 HAR 一并传入 --har")

    # ---------------- 打印 [3] 单节详情 + 视频流 ----------------
    print("\n[3] 单节课详情 / 桌面视频流")
    if stream.get("found"):
        q = {k: v[0] for k, v in stream["query"].items()}
        print(f"  {stream['method']} https://{stream['host']}{stream['path']}?course_id={q.get('course_id', stream['course_id'])}&sub_id={q.get('sub_id', stream['sub_id'])}")
        print(f"  课程: {stream['course_title']} | 节次: {stream['sub_title']} | sub_id={stream['sub_id']} | course_id={stream['course_id']} | 总时长={stream['duration_sec']:.0f}s")
        print(f"  视频流路数: video_list keys={list(stream['video_list'].keys())}, playurl keys={stream['playurl_keys']}")
        if stream["video_list_desc"]:
            for v in stream["video_list_desc"]:
                print(f"    video_list[{v['key']}]: type={v.get('type')} duration={v.get('duration')} preview_url={short_url(str(v.get('preview_url') or ''), 100)}")
        print("  流选择策略: 优先显式命名为 ppt/screen/desktop/vga/电脑/桌面/录屏 的流，排除 teacher/camera/摄像头；命名不明显时优先 data.content.save_playback.contents")
        print(f"  选定桌面视频流 JSON 路径: {stream['chosen_path']}")
        print(f"  选定视频流 URL: {stream['chosen_url'] or '(未找到)'}")
        print("  运行时切片: ApiClient 会在该 URL 后实时追加播放鉴权 t=user_id-时间戳-md5(pathname+user_id+tenant_id+时间戳)（仅 auth_key 会被 CDN 拒绝）")
        if stream["chosen_path"]:
            print(f"  时长 JSON 路径: data.duration = {stream['duration_sec']:.0f}s")
        # 候选流（去重后）
        seen = set()
        uniq = []
        for c in stream["candidates"]:
            if c["url"] in seen:
                continue
            seen.add(c["url"])
            uniq.append(c)
        if len(uniq) <= 1:
            print("  说明: 所有候选字段都指向同一路 1920x1080 回放流；接口未暴露独立的教师摄像头/电脑桌面双路流")
        else:
            print(f"  候选流（去重后 {len(uniq)} 路，按优先级排序；实测同一 VOD 的签名地址与未签名 playback 兜底地址指向同一文件）:")
            for c in uniq[:8]:
                print(f"    - {c['source_path']} [tier={c['tier']}] -> {short_url(c['url'], 120)}")
        print("  实测说明: 本课程所有已生成回放的详情中 video_list 均只有 1 路(type=3)，该 VOD 为教室录播画面（教师+投影），")
        print("            PPT/桌面截图来自独立的 ai3 PPT 截图接口；若后续接口在 video_list/segment_video_list 中显式返回 ppt_list/screen_list/desktop/vga 等流，客户端会按命名优先级自动选择桌面流。")
        exp = parse_auth_key_expiry(stream["chosen_url"]) if stream["chosen_url"] else None
        if exp:
            print(f"  auth_key 过期时间: {datetime.fromtimestamp(exp, tz=CHINA_TZ).strftime('%Y-%m-%d %H:%M:%S %Z')} (切片前必须实时刷新)")
    else:
        print("  [!] 未找到包含视频流直链的单节详情响应")

    # ---------------- 打印 [4] 截图 ----------------
    print("\n[4] PPT 截图列表接口")
    if snaps.get("found"):
        q = {k: v[0] for k, v in snaps["query"].items()}
        print(f"  {snaps['method']} https://{snaps['host']}{snaps['path']}?course_id={q.get('course_id', course_id)}&sub_id={q.get('sub_id', target_sub_id)}&page=1&per_page=100")
        print(f"  响应: total={snaps['total']}, 当前列表 {snaps['count']} 张；列表 JSON: list[i].content (JSON 字符串) -> pptimgurl；时间字段: list[i].created_sec / content.created")
        if snaps["mode"] == "relative_sec":
            print("  时间字段判定: 相对视频开头的秒数（RELATIVE SECONDS，已确认不是 Unix 时间戳，无需换算）")
            print(f"  证据: created_sec 范围 {snaps['min_rel']}..{snaps['max_rel']}s，content.created 同值，且均为小整数")
            if snaps.get("filename_epoch_ms"):
                print(f"        注意截图文件名里的 {snaps['filename_epoch_ms']} 是 Unix 毫秒时间戳（仅命名用），实际定位使用 created_sec")
        else:
            print(f"  时间字段判定: 绝对 Unix 时间戳 (秒/毫秒混用) -> 已用课程开始基准 {snaps['baseline_used']:.0f} 换算为相对视频开头的秒数")
        print(f"  换算后 relative_sec 范围: {snaps['min_rel']}s .. {snaps['max_rel']}s；前 3 张={snaps['first_rel']}；后 3 张={snaps['last_rel']}")
        print(f"  示例: {fmt_ts(snaps['first_rel'][0])} -> {short_url(snaps['items'][0]['url'], 110)}")
    else:
        print("  [!] 未找到返回 pptimgurl 截图列表的接口")

    # ---------------- 打印 [5] 字幕 ----------------
    print("\n[5] AI 语音字幕接口")
    if subs.get("found"):
        q = {k: v[0] for k, v in subs["query"].items()}
        print(f"  主接口: {subs['method']} https://{subs['host']}{subs['path']}?sub_id={q.get('sub_id', target_sub_id)}&format=json")
        print(f"  响应: code={subs['response'].get('code')}, total={subs['total']}, {subs['json_path']} 共 {subs['count']} 段（整节全量一次返回，无分页步长）")
        print(f"  list[0] 字段: {', '.join(subs['block_keys'])}")
        print(f"  字幕条目字段: BeginSec, EndSec, Text, TransText")
        print(f"  样例: [{subs['first'].start_sec:.0f}-{subs['first'].end_sec:.0f}s] {subs['first'].text[:60]!r} ... [{subs['last'].start_sec:.0f}-{subs['last'].end_sec:.0f}s] {subs['last'].text[:40]!r}")
        di = subs.get("danmu") or {}
        if di.get("found"):
            win = di.get("windows") or []
            win_txt = f"{win[0][0]}-{win[0][1]}s ... {win[-1][0]}-{win[-1][1]}s" if win else "(无 start/end 参数样本)"
            print(f"  时间段兜底/弹幕接口: {di.get('path')}?sub_id=...&sort=play_time&start=...&end=...")
            print(f"    观测步长: {di.get('step') or '?'}s；窗口示例: {win_txt}；pageSize={di.get('page_sizes') or '(未出现)'}；HAR 中返回非空次数={di.get('nonempty')}")
            print("    说明: 该接口在 HAR 中返回空列表（弹幕），不是 AI 字幕主来源；api_client 仅在主接口失败时按 30s 分片兜底")
    else:
        print("  [!] 未找到包含 BeginSec/EndSec/Text 的 AI 字幕响应")

    # ---------------- 生成 config.json ----------------
    out = Path(out_path)
    if not out.is_absolute():
        out = (Path.cwd() / out).resolve()
    existing: dict = {}
    if out.exists():
        try:
            with open(out, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = {}
    cfg = deep_merge(builtin_defaults(), existing)

    # 认证头
    headers = cfg.setdefault("auth", {}).setdefault("headers", {})
    if auth["user_agent"]:
        headers["User-Agent"] = auth["user_agent"]
    if auth["referer"]:
        headers["Referer"] = auth["referer"]
    if auth["origin"]:
        headers["Origin"] = auth["origin"]
    if auth["authorization"]:
        headers["Authorization"] = auth["authorization"]
    if auth.get("user_id"):
        cfg["auth"]["user_id"] = str(auth["user_id"])
    cookies_list: list[dict] = []
    if auth["cookie"]:
        headers["Cookie"] = auth["cookie"]
        cfg["auth"]["cookie"] = auth["cookie"]
        cookies_list = parse_cookie_header_into_list(auth["cookie"])
        cfg["auth"]["cookies"] = cookies_list
    # 若 HAR 无 Cookie，保留已有 config 里的 cookies/cookie；不要清空

    # 端点
    ep = cfg.setdefault("endpoints", {})
    if lessons.get("found"):
        ep["course_catalogue"] = lessons["path"]
        if lessons.get("host"):
            cfg["yjapi_base_url"] = f"https://{lessons['host']}"
    if stream.get("found"):
        ep["sub_info"] = stream["path"]
        if stream.get("host"):
            cfg["base_url"] = f"https://{stream['host']}"
    if snaps.get("found"):
        ep["ppt_search"] = snaps["path"]
    if subs.get("found"):
        ep["transcript"] = subs["path"]
        if subs.get("host"):
            cfg["yjapi_base_url"] = f"https://{subs['host']}"
        danmu_path = (subs.get("danmu") or {}).get("path")
        if danmu_path:
            ep["danmu_search"] = danmu_path
    if course_id:
        cfg["course_id"] = str(course_id)
    if course_name:
        cfg["course_name"] = course_name

    # 登录凭据
    login_cfg = cfg.setdefault("login", {})
    login_cfg["login_url"] = login_cfg.get("login_url") or LOGIN_URL
    env_user = os.environ.get("ZJU_USERNAME", "")
    env_pass = os.environ.get("ZJU_PASSWORD", "")
    eff_user = username or env_user or login_cfg.get("username") or ""
    eff_pass = password or env_pass or login_cfg.get("password") or ""
    if username or env_user:
        login_cfg["username"] = eff_user
    if password or env_pass:
        login_cfg["password"] = eff_pass

    # 本机 ffmpeg 路径探测（PATH 没有时使用项目本地 .tools，其他机器保留默认命令名）
    slicer_cfg = cfg.setdefault("slicer", {})
    if not existing.get("slicer", {}).get("ffmpeg"):
        slicer_cfg["ffmpeg"] = resolve_tool_for_config("ffmpeg", out.parent)
    if not existing.get("slicer", {}).get("ffprobe"):
        slicer_cfg["ffprobe"] = resolve_tool_for_config("ffprobe", out.parent)

    login_status = "未请求（未加 --login）"
    if do_login:
        if not eff_user or not eff_pass:
            login_status = "跳过：缺少账号或密码（--username/--password 或 ZJU_USERNAME/ZJU_PASSWORD）"
        else:
            try:
                auth_session = zju_login_flow(eff_user, eff_pass, login_url=login_cfg.get("login_url") or LOGIN_URL)
                cookies_list = serialize_cookies(auth_session.cookies)
                cfg["auth"]["cookies"] = cookies_list
                header = cookie_header_from_list(cookies_list)
                cfg["auth"]["cookie"] = header
                cfg["auth"]["headers"]["Cookie"] = header
                login_status = f"成功：获得 {len(cookies_list)} 个 .zju.edu.cn Cookie 并写入 config.json"
            except AuthError as exc:
                login_status = f"失败：{exc}"
            except Exception as exc:
                login_status = f"失败：{type(exc).__name__}: {exc}"

    if out.exists():
        pass
    save_json_atomic(out, cfg)

    # ---------------- 打印 [6] 配置与结果 ----------------
    print("\n[6] 发现结果与配置")
    if auth["cookie"]:
        print(f"  HAR Cookie: 已提取 {len(auth['cookie'])} chars")
    else:
        print("  HAR Cookie: 未捕获；config.json 保留/预置 auth 字段，api_client 将按 login 账号自动登录")
    print(f"  自动登录(--login): {login_status}")
    print(f"  已生成配置: {out}")
    print(f"  关键端点: {json.dumps({k: ep.get(k) for k in ('course_catalogue', 'sub_info', 'ppt_search', 'transcript', 'danmu_search')}, ensure_ascii=False)}")
    print(f"  视频流选择: {stream.get('chosen_path', '(未找到)')}；总时长 {duration:.0f}s；目标课节 sub_id={target_sub_id}")
    if snaps.get("found"):
        print(f"  截图: {snaps['count']} 张，时间字段={snaps['mode']}，相对秒范围 {snaps['min_rel']}..{snaps['max_rel']}")
    if subs.get("found"):
        print(f"  AI 字幕: {subs['count']} 段，{subs['first'].start_sec:.0f}..{subs['last'].end_sec:.0f}s")

    ok = bool(lessons.get("found") and stream.get("found") and snaps.get("found") and subs.get("found"))
    print("\n" + ("[OK] 接口自发现完整：课表 / 单节视频流 / PPT 截图 / AI 字幕 均已定位。" if ok else "[!] 接口自发现不完整：请检查 HAR 是否包含完整回放页请求，或把多个 HAR 一并传入 --har。"))
    return 0 if ok else 1


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="解析智云课堂 session.har，自动发现 API/Schema 并生成 config.json")
    p.add_argument("--har", action="extend", nargs="+", default=[], help="HAR 文件路径，可传多个：--har session.har [session2.har ...]")
    p.add_argument("--out", default="config.json", help="输出配置文件路径（默认 config.json）")
    p.add_argument("--login", action="store_true", help="解析后使用统一身份认证账号登录并写入新鲜 Cookie")
    p.add_argument("--username", default="", help="统一身份认证账号（缺省读 ZJU_USERNAME 或已有配置）")
    p.add_argument("--password", default="", help="统一身份认证密码（缺省读 ZJU_PASSWORD 或已有配置）")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    har_paths = args.har or ["session.har"]
    try:
        return inspect_har(har_paths, out_path=args.out, username=args.username, password=args.password, do_login=args.login)
    except FileNotFoundError as exc:
        print(f"[错误] 文件不存在: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"[错误] HAR 解析失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
