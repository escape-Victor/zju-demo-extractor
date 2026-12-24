"""智云课堂 API 客户端。

接口路径、字段名均来自 `scripts/inspect_har.py` 对真实 HAR 的自动发现：
- 课表目录: yjapi `/courseapi/v2/course/catalogue?course_id=...` -> `result.data[]`
- 单节详情/视频流: classroom `/courseapi/v3/portal-home-setting/get-sub-info`（有多路流时优先桌面/PPT 流）
- PPT 截图列表: classroom `/pptnote/v1/schedule/search-ppt` -> `list[].content`(JSON 字符串) + `created_sec`
- AI 字幕: yjapi `/courseapi/v3/web-socket/search-trans-result?sub_id=...&format=json`

所有针对 `*.zju.edu.cn` 的请求均通过 `requests.Session(trust_env=False)` 发出，
彻底绕过系统/环境变量中的 HTTP(S)_PROXY / ALL_PROXY；`*.zju.edu.cn` 流量绝不经过本地代理。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit, urlunsplit

import requests

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG_PATH = PROJECT_ROOT / "config.example.json"
CHINA_TZ = timezone(timedelta(hours=8))

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)
LOGIN_URL = "https://tgmedia.cmc.zju.edu.cn"


class ZjuError(RuntimeError):
    """Base error for this project."""


class AuthError(ZjuError):
    """登录/鉴权失败。"""


class ApiError(ZjuError):
    """智云课堂接口返回错误。"""


class StreamUnavailableError(ApiError):
    """该节次尚未生成回放/视频流（例如未来课次或正在处理）。"""


# ---------------------------------------------------------------------------
# 配置工具
# ---------------------------------------------------------------------------

def deep_merge(base: dict, override: dict) -> dict:
    """递归合并 dict；override 中的 list/scalar 直接覆盖。"""
    out = copy.deepcopy(base)
    for key, val in (override or {}).items():
        if isinstance(val, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], val)
        else:
            out[key] = copy.deepcopy(val)
    return out


def builtin_defaults() -> dict:
    """默认配置（以 config.example.json 为唯一来源）。"""
    try:
        with open(EXAMPLE_CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {
            "base_url": "https://classroom.zju.edu.cn",
            "yjapi_base_url": "https://yjapi.cmc.zju.edu.cn",
            "tenant_id": 112,
            "course_id": "",
            "course_name": "",
            "auth": {"headers": {"User-Agent": DEFAULT_UA, "Referer": "https://classroom.zju.edu.cn/", "Origin": "https://classroom.zju.edu.cn"}, "cookie": "", "cookies": []},
            "login": {"login_url": LOGIN_URL, "username": "", "password": ""},
            "endpoints": {
                "course_catalogue": "/courseapi/v2/course/catalogue",
                "sub_info": "/courseapi/v3/portal-home-setting/get-sub-info",
                "ppt_search": "/pptnote/v1/schedule/search-ppt",
                "transcript": "/courseapi/v3/web-socket/search-trans-result",
                "danmu_search": "/courseapi/v2/danmu/search",
            },
            "http": {"timeout_sec": 30, "image_workers": 6, "max_retries": 2, "subtitles_per_page": 5000, "danmu_window_sec": 30},
            "detector": {},
            "slicer": {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "workers": 2, "min_valid_size_bytes": 102400, "timeout_sec": 1800, "probe_timeout_sec": 30},
            "output": {"dir": "output", "course_dir_template": "output/{course_name}", "clips_dir_template": "clips/{sub_id}", "thumbs_dir_template": "thumbs/{sub_id}", "index_filename": "demo_index.md", "manifest_filename": "manifest.json"},
            "cache": {"dir": "cache", "thumbnails": True, "subtitles": True},
        }


def load_config(config_path: str | os.PathLike = "config.json") -> tuple[dict, Path]:
    """读取 config.json 并与默认配置合并，返回 (config, config 所在目录)。"""
    path = Path(config_path).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    if not path.exists():
        raise FileNotFoundError(
            f"找不到配置文件 {path}。请先复制 config.example.json 为 config.json，"
            "或运行 `python -m src.cli inspect --har session.har` 生成。"
        )
    with open(path, "r", encoding="utf-8") as f:
        user_cfg = json.load(f)
    cfg = deep_merge(builtin_defaults(), user_cfg)
    return cfg, path.parent


def save_json_atomic(path: Path, data: Any) -> None:
    """原子写入 JSON 文件（UTF-8，保留中文）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def resolve_under(base_dir: Path, rel_or_abs: str | os.PathLike) -> Path:
    p = Path(rel_or_abs)
    return p if p.is_absolute() else (base_dir / p)


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------

@dataclass
class LessonMeta:
    sub_id: str
    course_id: str
    title: str
    date: str
    period: str
    start_at: int
    lecturer: str = ""
    status: str = ""
    raw: dict = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict:
        return {
            "sub_id": self.sub_id,
            "course_id": self.course_id,
            "title": self.title,
            "date": self.date,
            "period": self.period,
            "start_at": self.start_at,
            "lecturer": self.lecturer,
            "status": self.status,
        }


@dataclass
class StreamInfo:
    sub_id: str
    course_id: str
    url: str
    duration_sec: float
    course_title: str = ""
    sub_title: str = ""
    begin_time: float = 0.0
    start_at: float = 0.0
    end_at: float = 0.0
    teachers: list[str] = field(default_factory=list)
    selected_path: str = ""
    expires_at: Optional[int] = None

    def redacted_url(self) -> str:
        """日志用：隐藏 auth_key / t 等签名参数。"""
        try:
            sp = urlsplit(self.url)
            q = re.sub(r"auth_key=[^&]+", "auth_key=***", sp.query)
            q = re.sub(r"(^|&)t=[^&]+", r"\1t=***", q)
            return urlunsplit((sp.scheme, sp.netloc, sp.path, q, ""))
        except Exception:
            return "<invalid-url>"


@dataclass
class Snapshot:
    relative_sec: float
    img_url: str
    raw_time: Any = None
    time_mode: str = "relative_sec"

    def to_dict(self) -> dict:
        return {"relative_sec": self.relative_sec, "img_url": self.img_url, "time_mode": self.time_mode}


@dataclass
class SubtitleItem:
    start_sec: float
    end_sec: float
    text: str

    def to_dict(self) -> dict:
        return {"start_sec": self.start_sec, "end_sec": self.end_sec, "text": self.text}


# ---------------------------------------------------------------------------
# 统一身份认证登录（ZJUAM，raw RSA，与浏览器登录页 security.js 一致）
# ---------------------------------------------------------------------------

def zjuam_encrypt_password(password: str, modulus_hex: str, exponent_hex: str) -> str:
    """复现 ZJUAM 登录页的密码加密。

    `security.js` 的 `RSAUtils.encryptedString` 并非标准 PKCS#1 v1.5：
    1. 密码字符串先反转；
    2. 每个字符按 8bit 放入定长 chunk（2 * (modulus 的 16bit digit 数 - 1) 字节），
       右侧补 0；
    3. 按小端整数做教科书式 RSA：c = m^e mod n；
    4. 输出十六进制字符串。
    用标准 PKCS#1 v1.5 会得到“用户名或密码错误”，因此这里必须按前端原始算法实现。
    """
    if not password:
        raise AuthError("密码为空")
    n = int(modulus_hex, 16)
    e = int(exponent_hex, 16)
    digits = (len(modulus_hex) + 3) // 4
    chunk_size = 2 * (digits - 1)
    rev = password[::-1].encode("utf-8")
    if len(rev) > chunk_size:
        raise AuthError("密码过长，无法按 ZJUAM 前端 RSA 分块加密")
    buf = rev + b"\x00" * (chunk_size - len(rev))
    m_int = int.from_bytes(buf, "little")
    c_int = pow(m_int, e, n)
    out = format(c_int, "x")
    # JS biToHex 以 16bit digit 为单位输出，每个 digit 固定 4 个 hex 字符
    if len(out) % 4:
        out = out.rjust(len(out) + (4 - len(out) % 4), "0")
    return out


def _find_hidden_input(html: str, name: str) -> str:
    for tag in re.findall(r"<input\b[^>]*>", html, flags=re.I):
        if re.search(rf'name=["\']{re.escape(name)}["\']', tag, flags=re.I):
            m = re.search(r'value=["\']([^"\']*)["\']', tag, flags=re.I)
            return m.group(1) if m else ""
    return ""


def _html_error_message(html: str) -> str:
    # errormsg 内可能嵌套 <span id="msg">，优先提取具体错误文本
    m = re.search(r'id=["\']msg["\'][^>]*>([\s\S]*?)</', html, flags=re.I)
    if m:
        text = re.sub(r"<[^>]+>", " ", m.group(1))
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            return text
    m = re.search(r'id=["\']errormsg["\'][^>]*>([\s\S]*?)</', html, flags=re.I)
    if m:
        text = re.sub(r"<[^>]+>", " ", m.group(1))
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            return text[:300]
    return ""


def zju_login_flow(username: str, password: str, login_url: str = LOGIN_URL, timeout: float = 30.0) -> requests.Session:
    """通过 tgmedia -> yjapi casapi -> ZJUAM OAuth 登录，返回持有有效 `.zju.edu.cn` Cookie 的 Session。"""
    if not username or not password:
        raise AuthError("缺少统一身份认证账号或密码")
    s = requests.Session()
    s.trust_env = False  # 关键：绕过所有系统代理
    s.proxies = {}
    ua = DEFAULT_UA
    s.headers.update({
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    try:
        r = s.get(login_url, timeout=timeout, allow_redirects=True)
    except requests.RequestException as exc:
        raise AuthError(f"无法访问登录入口 {login_url}: {exc}") from exc
    login_page_url = r.url
    if "zjuam.zju.edu.cn" not in login_page_url or "/cas/login" not in login_page_url:
        # 极少数情况下入口已处于登录态；若已拿到关键 Cookie 则直接返回，否则报错
        if any(c.name == "_token" for c in s.cookies):
            return s
        raise AuthError(f"登录入口未跳转到 ZJUAM 登录页：{login_page_url}")
    if "不允许使用CAS" in r.text or "未认证授权服务" in r.text:
        raise AuthError("ZJUAM 拒绝该 CAS 服务，请检查登录入口或稍后重试")

    # 验证码状态
    try:
        kaptcha = s.get(
            "https://zjuam.zju.edu.cn/cas/v2/getKaptchaStatus",
            headers={"Referer": login_page_url},
            timeout=timeout,
        ).text.strip().lower()
    except requests.RequestException:
        kaptcha = "false"
    if kaptcha == "true":
        raise AuthError(
            "ZJUAM 当前要求图形验证码/二次验证，无法纯命令行登录。"
            "请在浏览器登录 classroom.zju.edu.cn 后导出含 Cookie 的 HAR，"
            "或手动把 Cookie 写入 config.json 的 auth.headers.Cookie / auth.cookies。"
        )

    execution = _find_hidden_input(r.text, "execution")
    if not execution:
        raise AuthError("ZJUAM 登录页缺少 execution 字段（页面结构可能已变化）")
    ys = _find_hidden_input(r.text, "ys") or "5"

    try:
        pk = s.get(
            "https://zjuam.zju.edu.cn/cas/v2/getPubKey",
            headers={"Referer": login_page_url, "Accept": "application/json, text/javascript, */*; q=0.01"},
            timeout=timeout,
        ).json()
        modulus_hex = str(pk["modulus"])
        exponent_hex = str(pk["exponent"])
    except (requests.RequestException, ValueError, KeyError) as exc:
        raise AuthError(f"获取 ZJUAM 公钥失败: {exc}") from exc

    encrypted = zjuam_encrypt_password(password, modulus_hex, exponent_hex)
    form = {
        "username": username,
        "password": encrypted,
        "authcode": "",
        "rememberMe": "true",
        "execution": execution,
        "_eventId": "submit",
        "ys": ys,
    }
    try:
        r2 = s.post(
            login_page_url,
            data=form,
            headers={
                "Referer": login_page_url,
                "Origin": "https://zjuam.zju.edu.cn",
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
            timeout=timeout,
            allow_redirects=True,
        )
    except requests.RequestException as exc:
        raise AuthError(f"提交 ZJUAM 登录请求失败: {exc}") from exc

    cookies_now = {c.name: c.value for c in s.cookies}
    still_login = "zjuam.zju.edu.cn" in r2.url and "/cas/login" in r2.url
    if still_login or ("_token" not in cookies_now and "JWTUser" not in cookies_now):
        msg = _html_error_message(r2.text) or "账号或密码错误，或登录被风控拦截"
        raise AuthError(f"ZJUAM 登录失败：{msg}")
    logger.info("统一身份认证登录成功（账号 %s）", username)
    return s


def _is_zju_domain(domain: str) -> bool:
    d = (domain or "").lstrip(".").lower()
    return d == "zju.edu.cn" or d.endswith(".zju.edu.cn")


def serialize_cookies(jar: requests.cookies.RequestsCookieJar) -> list[dict]:
    out: list[dict] = []
    seen = set()
    for c in jar:
        if not _is_zju_domain(c.domain):
            continue
        key = (c.name, c.domain, c.path)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "name": c.name,
            "value": c.value,
            "domain": c.domain or ".zju.edu.cn",
            "path": c.path or "/",
            "expires": c.expires,
        })
    return out


def cookie_header_from_list(cookies: Iterable[dict]) -> str:
    parts, seen = [], set()
    for c in cookies:
        name = c.get("name")
        if not name or name in seen:
            continue
        seen.add(name)
        parts.append(f"{name}={c.get('value', '')}")
    return "; ".join(parts)


# ---------------------------------------------------------------------------
# 视频流选择辅助
# ---------------------------------------------------------------------------

_POSITIVE_STREAM_HINTS = (
    "ppt", "screen", "vga", "desktop", "pc_", "_pc", "电脑", "桌面", "录屏", "slide", "workspace",
)
_NEGATIVE_STREAM_HINTS = (
    "teacher", "camera", "teach", "教师", "摄像头", "老师", "face", "student", "学生", "webcam",
)


def _looks_like_stream_url(url: Any) -> bool:
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return False
    low = url.lower()
    return ".mp4" in low or ".m3u8" in low or "auth_key=" in low


def _stream_label_from_entry(entry: dict) -> str:
    keep_keys = (
        "name", "title", "label", "type", "video_type", "play_type", "screen_type",
        "file_type", "source_type", "source", "desc", "description", "remark", "play_msg",
    )
    bits = []
    for k in keep_keys:
        v = entry.get(k)
        if isinstance(v, (str, int, float)) and str(v).strip():
            bits.append(f"{k}={v}")
    return " ".join(bits)


def _collect_url_entries(obj: Any, path: str, label_hint: str, ordered: list[dict]) -> None:
    if obj is None:
        return
    if isinstance(obj, str):
        if _looks_like_stream_url(obj):
            ordered.append({"url": obj, "source_path": path, "label": f"{label_hint} {path}"})
        return
    if isinstance(obj, list):
        for i, item in enumerate(obj):
            _collect_url_entries(item, f"{path}[{i}]", label_hint, ordered)
        return
    if isinstance(obj, dict):
        meta_label = _stream_label_from_entry(obj)
        combined_hint = f"{label_hint} {meta_label}".strip()
        # 先直接找常见 URL 字段
        found_direct = False
        for url_key in ("preview_url", "temp_preivew_url", "temp_preview_url", "play_url", "url", "file_name", "contents", "src"):
            val = obj.get(url_key)
            if _looks_like_stream_url(val):
                ordered.append({
                    "url": val,
                    "source_path": f"{path}.{url_key}",
                    "label": f"{combined_hint} {url_key}",
                })
                found_direct = True
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                child_hint = combined_hint if isinstance(v, dict) else f"{combined_hint} {k}"
                _collect_url_entries(v, f"{path}.{k}", child_hint, ordered)
            elif isinstance(v, str) and _looks_like_stream_url(v) and not found_direct:
                ordered.append({
                    "url": v,
                    "source_path": f"{path}.{k}",
                    "label": f"{combined_hint} {k}",
                })


def collect_stream_candidates(detail_data: dict) -> list[dict]:
    """从 get-sub-info 的 data 中按优先级收集候选视频流。"""
    content = detail_data.get("content") if isinstance(detail_data.get("content"), dict) else {}
    raw: list[dict] = []

    # 1) save_playback（真实回放签名地址，通常就是桌面/PPT 录制流）
    save = content.get("save_playback") if isinstance(content.get("save_playback"), dict) else {}
    if isinstance(save, dict):
        if _looks_like_stream_url(save.get("contents")):
            raw.append({"url": save["contents"], "source_path": "data.content.save_playback.contents", "label": "save_playback"})
        arr = save.get("play_addres_arr")
        if isinstance(arr, dict):
            for k, v in arr.items():
                if _looks_like_stream_url(v):
                    raw.append({"url": v, "source_path": f"data.content.save_playback.play_addres_arr.{k}", "label": f"save_playback {k}"})

    # 2) video_list（可能同时包含教师摄像头与电脑桌面流）
    video_list = detail_data.get("video_list")
    if isinstance(video_list, dict):
        for k, v in video_list.items():
            if isinstance(v, dict):
                label = f"{k} {_stream_label_from_entry(v)}"
                for url_key in ("preview_url", "temp_preivew_url", "temp_preview_url", "play_url", "url"):
                    if _looks_like_stream_url(v.get(url_key)):
                        raw.append({"url": v[url_key], "source_path": f"data.video_list.{k}.{url_key}", "label": label})
            elif _looks_like_stream_url(v):
                raw.append({"url": v, "source_path": f"data.video_list.{k}", "label": str(k)})
    elif isinstance(video_list, list):
        for i, v in enumerate(video_list):
            _collect_url_entries(v, f"data.video_list[{i}]", "video_list", raw)

    # 3) playurl（按客户端/清晰度分组的 URL 映射）
    playurl = detail_data.get("playurl")
    if isinstance(playurl, dict):
        for k, v in playurl.items():
            if _looks_like_stream_url(v):
                raw.append({"url": v, "source_path": f"data.playurl.{k}", "label": f"playurl {k}"})
    elif isinstance(playurl, list):
        for i, v in enumerate(playurl):
            if _looks_like_stream_url(v):
                raw.append({"url": v, "source_path": f"data.playurl[{i}]", "label": f"playurl {i}"})

    # 4) segment_video_list（ppt_list / teacher_list / student_list 等显式分路）
    seg = content.get("segment_video_list")
    if isinstance(seg, dict):
        for sk, sv in seg.items():
            if isinstance(sv, dict):
                for kind in ("ppt_list", "screen_list", "desktop_list", "vga_list", "teacher_list", "student_list"):
                    if sv.get(kind):
                        _collect_url_entries(sv[kind], f"data.content.segment_video_list.{sk}.{kind}", kind, raw)

    # 5) 兜底：未签名 playback URL / file_list 中的 mp4
    playback = content.get("playback")
    if isinstance(playback, dict) and _looks_like_stream_url(playback.get("url")):
        raw.append({"url": playback["url"], "source_path": "data.content.playback.url", "label": "playback fallback"})
    file_list = content.get("file_list")
    if isinstance(file_list, dict):
        _collect_url_entries(file_list, "data.content.file_list", "file_list", raw)

    # 去重（同 URL 保留路径优先级最高/最先出现者），并评分
    dedup: list[dict] = []
    seen_urls = set()
    for idx, cand in enumerate(raw):
        if cand["url"] in seen_urls:
            continue
        seen_urls.add(cand["url"])
        text = f"{cand['source_path']} {cand.get('label', '')}".lower()
        pos = any(h in text for h in _POSITIVE_STREAM_HINTS)
        neg = any(h in text for h in _NEGATIVE_STREAM_HINTS)
        if pos and not neg:
            tier = 3
        elif not neg:
            tier = 2
        else:
            tier = 0
        spath = cand["source_path"]
        if pos and not neg:
            base_rank = 0
        elif spath.startswith("data.content.save_playback.contents"):
            base_rank = 1
        elif spath.startswith("data.video_list"):
            base_rank = 2
        elif spath.startswith("data.playurl"):
            base_rank = 3
        elif spath.startswith("data.content.save_playback"):
            base_rank = 4
        elif "segment_video_list" in spath:
            base_rank = 5
        else:
            base_rank = 6
        cand = dict(cand)
        cand.update({"tier": tier, "positive": pos, "negative": neg, "base_rank": base_rank, "order": idx})
        dedup.append(cand)
    dedup.sort(key=lambda c: (-c["tier"], c["base_rank"], -c["positive"], c["order"]))
    return dedup


def select_best_stream(detail_data: dict) -> Optional[dict]:
    candidates = collect_stream_candidates(detail_data)
    return candidates[0] if candidates else None


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or isinstance(val, bool):
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def add_vod_play_auth_token(url: str, user_id: str, tenant_id: Any = 112, ts: Optional[int] = None) -> str:
    """为 VOD 签名直链追加智云课堂前端播放鉴权参数 `t`。

    HAR 中浏览器实际请求的 VOD 地址除了 `auth_key` 还带有：
        &t=<user_id>-<unix_ts>-<md5(pathname + user_id + tenant_id + unix_ts)>
    该算法来自前端 static/js 中 OPEN_PLAY_AUTH 逻辑；缺少 t 或签名错误时 CDN 返回 403。
    其中 user_id 是 `/userapi/v1/infosimple` 返回的 params.id（不是登录账号字符串）。
    """
    if not url or "auth_key=" not in url or not user_id:
        return url
    try:
        sp = urlsplit(url)
        if re.search(r"(?:^|[?&])t=", sp.query):
            return url
        ts_i = int(time.time()) if ts is None else int(ts)
        sign = hashlib.md5(f"{sp.path}{user_id}{tenant_id}{ts_i}".encode("utf-8")).hexdigest()
        sep = "&" if sp.query else "?"
        return f"{url}{sep}t={user_id}-{ts_i}-{sign}"
    except Exception:
        return url


def parse_auth_key_expiry(url: str) -> Optional[int]:
    try:
        m = re.search(r"[?&]auth_key=(\d+)-", url)
        if m:
            ts = int(m.group(1))
            if ts > 1_000_000_000:
                return ts
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# ApiClient
# ---------------------------------------------------------------------------

class ApiClient:
    def __init__(self, config_path: str | os.PathLike = "config.json", *, config: Optional[dict] = None, base_dir: Optional[Path] = None):
        if config is not None:
            self.cfg = config
            self.config_path = Path(config_path).resolve() if config_path else None
            self.base_dir = (base_dir or (self.config_path.parent if self.config_path else Path.cwd())).resolve()
        else:
            self.cfg, self.base_dir = load_config(config_path)
            self.config_path = resolve_under(Path.cwd(), config_path).resolve() if not Path(config_path).is_absolute() else Path(config_path).resolve()
            # load_config 已经 resolve；保持一致
            self.config_path = (Path.cwd() / config_path).resolve() if not Path(config_path).is_absolute() else Path(config_path).resolve()
        self.base_url = str(self.cfg.get("base_url") or "https://classroom.zju.edu.cn").rstrip("/")
        self.yjapi_base_url = str(self.cfg.get("yjapi_base_url") or "https://yjapi.cmc.zju.edu.cn").rstrip("/")
        self.tenant_id = self.cfg.get("tenant_id", 112)
        self.default_course_id = str(self.cfg.get("course_id") or "")

        self.session = requests.Session()
        self.session.trust_env = False  # 强制绕过系统代理
        self.session.proxies = {}
        self._setup_headers()
        self._load_auth_cookies()

        self._login_generation = 0
        self._auth_lock = threading.RLock()
        self.http_retries = int(self.cfg.get("http", {}).get("max_retries", 2))
        self.timeout = float(self.cfg.get("http", {}).get("timeout_sec", 30))
        self.last_snapshot_mode: str = "unknown"

    # ---- setup / auth -----------------------------------------------------
    def _setup_headers(self) -> None:
        auth_headers = (self.cfg.get("auth") or {}).get("headers") or {}
        ua = auth_headers.get("User-Agent") or auth_headers.get("user-agent") or DEFAULT_UA
        self.session.headers.update({
            "User-Agent": ua,
            "Referer": auth_headers.get("Referer") or auth_headers.get("referer") or "https://classroom.zju.edu.cn/",
            "Origin": auth_headers.get("Origin") or auth_headers.get("origin") or "https://classroom.zju.edu.cn",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })
        extra_authorization = auth_headers.get("Authorization") or auth_headers.get("authorization")
        if extra_authorization:
            self.session.headers["Authorization"] = extra_authorization

    def _load_auth_cookies(self) -> None:
        auth = self.cfg.get("auth") or {}
        loaded = 0
        for c in auth.get("cookies") or []:
            try:
                name, value = c.get("name"), c.get("value")
                if not name or value is None:
                    continue
                self.session.cookies.set(name, str(value), domain=c.get("domain") or ".zju.edu.cn", path=c.get("path") or "/")
                loaded += 1
            except Exception:
                continue
        header_cookie = auth.get("cookie") or (auth.get("headers") or {}).get("Cookie") or (auth.get("headers") or {}).get("cookie")
        if not loaded and header_cookie:
            sc = SimpleCookie()
            try:
                sc.load(header_cookie)
                for name, morsel in sc.items():
                    self.session.cookies.set(name, morsel.value, domain=".zju.edu.cn", path="/")
                    loaded += 1
            except Exception:
                # 回退：手动按 name=value 切分
                for part in header_cookie.split(";"):
                    if "=" in part:
                        name, value = part.split("=", 1)
                        if name.strip():
                            self.session.cookies.set(name.strip(), value.strip(), domain=".zju.edu.cn", path="/")
                            loaded += 1
        if loaded:
            logger.debug("已从 config.json 载入 %d 个 Cookie", loaded)

    def _persist_cookies(self) -> None:
        cookies = serialize_cookies(self.session.cookies)
        auth = self.cfg.setdefault("auth", {})
        auth["cookies"] = cookies
        header = cookie_header_from_list(cookies)
        auth["cookie"] = header
        headers = auth.setdefault("headers", {})
        if header:
            headers["Cookie"] = header
        if self.config_path is None:
            return
        try:
            # 重新读取磁盘上的 config，避免覆盖用户同时做的其它改动；只更新 auth 部分
            disk_cfg: dict = {}
            if self.config_path.exists():
                try:
                    with open(self.config_path, "r", encoding="utf-8") as f:
                        disk_cfg = json.load(f)
                except Exception:
                    disk_cfg = {}
            disk_auth = disk_cfg.setdefault("auth", {})
            disk_auth["cookies"] = cookies
            disk_auth["cookie"] = header
            disk_auth.setdefault("headers", {})["Cookie"] = header
            save_json_atomic(self.config_path, disk_cfg)
        except Exception as exc:
            logger.warning("刷新后的 Cookie 写回 %s 失败: %s", self.config_path, exc)

    def _can_login(self) -> bool:
        login_cfg = self.cfg.get("login") or {}
        return bool(
            (login_cfg.get("username") or os.environ.get("ZJU_USERNAME"))
            and (login_cfg.get("password") or os.environ.get("ZJU_PASSWORD"))
        )

    def refresh_login(self, seen_generation: Optional[int] = None) -> None:
        """调用统一身份认证刷新 Cookie，并把新 Cookie 写回 config.json。"""
        with self._auth_lock:
            if seen_generation is not None and self._login_generation > seen_generation:
                return  # 其它线程已经刷新过
            login_cfg = self.cfg.get("login") or {}
            username = login_cfg.get("username") or os.environ.get("ZJU_USERNAME", "")
            password = login_cfg.get("password") or os.environ.get("ZJU_PASSWORD", "")
            if not username or not password:
                raise AuthError(
                    "登录态失效且未配置账号密码。请运行 "
                    "`python scripts/inspect_har.py --har session.har --login --username ... --password ...`，"
                    "或在 config.json 的 login.username/login.password 中填写，或设置环境变量 ZJU_USERNAME/ZJU_PASSWORD。"
                )
            login_url = login_cfg.get("login_url") or LOGIN_URL
            auth_session = zju_login_flow(username, password, login_url=login_url, timeout=self.timeout)
            self.session.cookies.clear()
            self.session.cookies.update(auth_session.cookies)
            self._login_generation += 1
            self._persist_cookies()
            logger.info("登录态已刷新并写回 config.json")

    # ---- low-level HTTP ---------------------------------------------------
    def _request_raw(self, url: str, *, params: Optional[dict] = None, headers: Optional[dict] = None, stream: bool = False) -> requests.Response:
        max_retries = max(0, self.http_retries)
        auth_retried = False
        net_attempt = 0
        while True:
            gen = self._login_generation
            try:
                resp = self.session.get(url, params=params, headers=headers, timeout=self.timeout, stream=stream)
            except requests.RequestException as exc:
                if net_attempt < max_retries:
                    net_attempt += 1
                    time.sleep(min(2.0 * net_attempt, 5.0))
                    continue
                raise ApiError(f"请求失败 {url}: {exc}") from exc
            if resp.status_code in (401, 403):
                if not auth_retried:
                    try:
                        self.refresh_login(seen_generation=gen)
                    except AuthError:
                        raise
                    auth_retried = True
                    continue
                snippet = (resp.text or "")[:120].replace("\n", " ")
                raise AuthError(f"智云课堂接口返回 {resp.status_code}（{snippet or 'Forbidden'}）：登录态无效或无权访问 {url}")
            if resp.status_code in (429, 500, 502, 503, 504) and net_attempt < max_retries:
                net_attempt += 1
                time.sleep(min(2.0 * net_attempt, 5.0))
                continue
            if resp.status_code >= 400:
                snippet = (resp.text or "")[:160].replace("\n", " ")
                raise ApiError(f"HTTP {resp.status_code} {url}: {snippet}")
            return resp

    def _get_json(self, base: str, path: str, *, params: Optional[dict] = None, headers: Optional[dict] = None) -> Any:
        url = base.rstrip("/") + "/" + path.lstrip("/")
        resp = self._request_raw(url, params=params, headers=headers)
        try:
            return resp.json()
        except ValueError as exc:
            snippet = (resp.text or "")[:160].replace("\n", " ")
            raise ApiError(f"接口返回非 JSON 内容 {url}: {snippet}") from exc

    def _livingroom_referer(self, course_id: str, sub_id: str) -> str:
        return f"{self.base_url}/livingroom?course_id={course_id}&sub_id={sub_id}&tenant_code={self.tenant_id}"

    def _resolve_course_id(self, course_id: Optional[str]) -> str:
        cid = str(course_id or self.default_course_id or "").strip()
        if not cid:
            raise ApiError("缺少 course_id（请在 config.json 设置 course_id 或命令行传入 --course-id）")
        return cid

    # ---- API: 课表目录 ----------------------------------------------------
    def get_course_lessons(self, course_id: Optional[str] = None) -> list[LessonMeta]:
        cid = self._resolve_course_id(course_id)
        path = self.cfg["endpoints"]["course_catalogue"]
        data = self._get_json(self.yjapi_base_url, path, params={"course_id": cid})
        if not isinstance(data, dict) or not data.get("success", True):
            raise ApiError(f"课表接口返回失败: {str(data)[:200]}")
        result = data.get("result")
        rows = result.get("data") if isinstance(result, dict) else result
        if rows is None:
            rows = data.get("data")
        if not isinstance(rows, list):
            raise ApiError("课表接口响应中找不到 result.data 列表，可能接口结构已变化，请重新运行 inspect")

        lessons: list[LessonMeta] = []
        seen = set()
        for row in rows:
            if not isinstance(row, dict) or row.get("sub_id") in (None, ""):
                continue
            sub_id = str(row["sub_id"])
            if sub_id in seen:
                continue
            seen.add(sub_id)
            title = str(row.get("title") or row.get("sub_title") or "").strip()
            start_at = int(_safe_float(row.get("start_at"), 0))
            m = re.match(r"(\d{4}-\d{2}-\d{2})\s*(.*)", title)
            if m:
                date_str, period = m.group(1), m.group(2).strip()
            else:
                period = ""
                try:
                    date_str = datetime.fromtimestamp(start_at, tz=CHINA_TZ).strftime("%Y-%m-%d") if start_at else ""
                except Exception:
                    date_str = ""
            lessons.append(LessonMeta(
                sub_id=sub_id,
                course_id=str(row.get("course_id") or cid),
                title=title,
                date=date_str,
                period=period,
                start_at=start_at,
                lecturer=str(row.get("lecturer_name") or ""),
                status=str(row.get("status") if row.get("status") is not None else ""),
                raw=row,
            ))
        lessons.sort(key=lambda x: (x.start_at, x.date, x.sub_id))
        return lessons

    # ---- API: 单节详情 + 新鲜视频流 ---------------------------------------
    def _fetch_sub_info(self, sub_id: str, course_id: Optional[str] = None) -> dict:
        cid = self._resolve_course_id(course_id)
        path = self.cfg["endpoints"]["sub_info"]
        data = self._get_json(
            self.base_url, path,
            params={"course_id": cid, "sub_id": str(sub_id)},
            headers={"Referer": self._livingroom_referer(cid, str(sub_id))},
        )
        if not isinstance(data, dict):
            raise ApiError("单节详情接口返回格式异常")
        code = data.get("code")
        detail = data.get("data") if isinstance(data.get("data"), dict) else None
        if code not in (0, "0", 200, "200", None) or detail is None:
            raise StreamUnavailableError(f"sub_id={sub_id} 暂无可用详情/回放: {data.get('msg') or data.get('message') or code}")
        return detail

    def get_user_id(self) -> str:
        """获取当前登录用户 ID（`/userapi/v1/infosimple` 的 params.id），用于生成 VOD `t` 播放鉴权签名。"""
        uid = str((self.cfg.get("auth") or {}).get("user_id") or "").strip()
        if uid:
            return uid
        with self._auth_lock:
            uid = str((self.cfg.get("auth") or {}).get("user_id") or "").strip()
            if uid:
                return uid
            try:
                data = self._get_json(self.base_url, "/userapi/v1/infosimple")
                params = data.get("params") if isinstance(data, dict) else None
                if isinstance(params, dict):
                    uid = str(params.get("id") or params.get("user_id") or "").strip()
            except ZjuError as exc:
                logger.warning("获取 user_id 失败（VOD t 播放鉴权可能失败）: %s", exc)
                uid = ""
            if uid:
                self.cfg.setdefault("auth", {})["user_id"] = uid
                self._persist_user_id(uid)
            return uid

    def _persist_user_id(self, uid: str) -> None:
        if self.config_path is None:
            return
        try:
            if self.config_path.exists():
                with open(self.config_path, "r", encoding="utf-8") as f:
                    disk_cfg = json.load(f)
                disk_cfg.setdefault("auth", {})["user_id"] = uid
                save_json_atomic(self.config_path, disk_cfg)
        except Exception as exc:  # noqa: BLE001
            logger.debug("写回 user_id 到 config.json 失败: %s", exc)

    def get_fresh_stream_url(self, sub_id: str, course_id: Optional[str] = None) -> StreamInfo:
        """每次调用都实时请求 get-sub-info，返回最新签名 MP4 直链与时长。

        多路流选择策略：优先显式命名为 ppt/screen/desktop/vga/电脑/桌面/录屏 的流，
        排除 teacher/camera/摄像头 等教师机位；命名不明显时优先 `save_playback.contents`
        （真实回放签名地址）。本课程实测所有课次只有一路 type=3 的 1920x1080 教室录播流，
        不存在可选的独立桌面流；若接口返回双路流，命名评分逻辑会自动优先桌面/PPT 流。
        返回的 URL 已追加实时播放鉴权 `t` 参数（仅 auth_key 会被 VOD CDN 403）。
        """
        cid = self._resolve_course_id(course_id)
        detail = self._fetch_sub_info(sub_id, cid)
        candidates = collect_stream_candidates(detail)
        if not candidates:
            if str(detail.get("sub_status")) in ("1", "2", "3", "4", "5", "0") or not detail.get("video_list"):
                raise StreamUnavailableError(f"sub_id={sub_id} 尚未生成视频流（可能尚未下课/仍在处理）")
            raise StreamUnavailableError(f"sub_id={sub_id} 详情中未找到可用 MP4 视频流")

        chosen = candidates[0]
        duration = _safe_float(detail.get("duration"), 0.0)
        if duration <= 0:
            vl = detail.get("video_list")
            if isinstance(vl, dict):
                for v in vl.values():
                    if isinstance(v, dict):
                        duration = _safe_float(v.get("duration"), 0.0)
                        if duration > 0:
                            break
        if duration <= 0:
            # 最后兜底：从 save_playback 或候选 URL 无时长信息时保持 0，调用方应处理
            logger.warning("sub_id=%s 未能解析 duration_sec", sub_id)

        teachers: list[str] = []
        tr = detail.get("teachers")
        if isinstance(tr, dict):
            for t in tr.values():
                if isinstance(t, dict):
                    nm = str(t.get("realname") or t.get("name") or "").strip()
                    if nm and nm not in teachers:
                        teachers.append(nm)
        elif isinstance(tr, list):
            for t in tr:
                if isinstance(t, dict):
                    nm = str(t.get("realname") or "").strip()
                    if nm and nm not in teachers:
                        teachers.append(nm)

        url = str(chosen["url"])
        # VOD CDN 需要同时携带 auth_key 与前端播放鉴权 t 参数；t 用当前时间戳实时生成
        user_id = self.get_user_id()
        url_with_token = add_vod_play_auth_token(url, user_id, self.tenant_id)
        info = StreamInfo(
            sub_id=str(sub_id),
            course_id=str(detail.get("course_id") or cid),
            url=url_with_token,
            duration_sec=float(duration),
            course_title=str(detail.get("course_title") or "").strip(),
            sub_title=str(detail.get("sub_title") or detail.get("title") or "").strip(),
            begin_time=_safe_float(detail.get("begin_time"), 0.0),
            start_at=_safe_float(detail.get("start_at"), 0.0),
            end_at=_safe_float(detail.get("end_at"), 0.0),
            teachers=teachers,
            selected_path=str(chosen.get("source_path") or ""),
            expires_at=parse_auth_key_expiry(url),
        )
        return info

    # ---- API: PPT 截图列表 ------------------------------------------------
    def _normalize_snapshot_time(self, raw: float, baseline: Optional[float], mode: str) -> float:
        if mode == "absolute":
            ts = raw / 1000.0 if raw >= 1_000_000_000_000 else raw
            if baseline and baseline > 1_000_000_000:
                base = baseline / 1000.0 if baseline >= 1_000_000_000_000 else baseline
                return ts - base
            return ts
        return raw

    def get_snapshots(
        self,
        sub_id: str,
        course_id: Optional[str] = None,
        *,
        duration_sec: Optional[float] = None,
        begin_time: Optional[float] = None,
        start_at: Optional[float] = None,
        force_refresh: bool = False,
    ) -> list[Snapshot]:
        """返回按 relative_sec 升序排列的 PPT/桌面截图。

        `created_sec` 若为 Unix 毫秒/秒时间戳，会使用课程开始基准 (`begin_time` / `start_at`)
        自动换算为从视频开头 0 秒起的相对秒数；本课程接口实际返回的是相对秒数（如 2, 60, ...）。
        """
        cid = self._resolve_course_id(course_id)
        path = self.cfg["endpoints"]["ppt_search"]
        per_page = 100
        raw_items: list[dict] = []
        page = 1
        total = None
        while page <= 100:
            data = self._get_json(
                self.base_url, path,
                params={"course_id": cid, "sub_id": str(sub_id), "page": page, "per_page": per_page},
                headers={"Referer": self._livingroom_referer(cid, str(sub_id))},
            )
            if not isinstance(data, dict):
                raise ApiError("截图列表接口返回格式异常")
            code = data.get("code")
            if code not in (0, "0", 200, "200", None):
                raise ApiError(f"截图列表接口返回失败 code={code} msg={data.get('msg')}")
            lst = data.get("list") or data.get("data") or []
            if not isinstance(lst, list):
                break
            total = int(_safe_float(data.get("total"), 0)) or total
            raw_items.extend([x for x in lst if isinstance(x, dict)])
            if not lst or (total and len(raw_items) >= total) or (not total and len(lst) < per_page):
                break
            page += 1

        parsed: list[dict] = []
        for item in raw_items:
            c_raw = item.get("content")
            c: dict = {}
            if isinstance(c_raw, dict):
                c = c_raw
            elif isinstance(c_raw, str) and c_raw.strip():
                try:
                    c = json.loads(c_raw)
                except ValueError:
                    c = {}
            img_url = c.get("pptimgurl") or c.get("pptthumb") or item.get("pptimgurl") or item.get("img_url") or item.get("url")
            if not img_url:
                continue
            raw_t = item.get("created_sec")
            if raw_t is None:
                raw_t = c.get("created")
            if raw_t is None:
                raw_t = item.get("created") or item.get("time") or item.get("timestamp")
            if raw_t is None:
                continue
            raw_val = _safe_float(raw_t, float("nan"))
            if raw_val != raw_val:  # NaN
                continue
            parsed.append({"raw": raw_val, "url": str(img_url)})

        if not parsed:
            self.last_snapshot_mode = "empty"
            return []

        values = [p["raw"] for p in parsed]
        # 判断时间字段单位：本课程 created_sec 为相对秒；若为 Unix 秒/毫秒则需换算
        if all(v < 1_000_000_000 for v in values):
            mode = "relative_sec"
        elif all(v >= 1_000_000_000 for v in values):
            mode = "absolute"
        else:
            # 混合情况：按每项自身判断，但记录 mixed
            mode = "mixed"
        self.last_snapshot_mode = mode

        baseline = None
        if mode in ("absolute", "mixed"):
            baseline = begin_time or start_at
            if not baseline:
                try:
                    detail = self._fetch_sub_info(str(sub_id), cid)
                    baseline = _safe_float(detail.get("begin_time"), 0.0) or _safe_float(detail.get("start_at"), 0.0)
                except ZjuError as exc:
                    logger.warning("换算绝对截图时间戳时获取课程基准时间失败: %s", exc)
            abs_values = []
            for v in values:
                if v >= 1_000_000_000:
                    abs_values.append(v / 1000.0 if v >= 1_000_000_000_000 else v)
            if abs_values:
                max_abs = max(abs_values)
                dur = duration_sec or 0.0
                candidates_base = [b for b in (begin_time, start_at) if b]
                if baseline and baseline not in candidates_base:
                    candidates_base.insert(0, baseline)
                valid_base = None
                for b in candidates_base:
                    bsec = b / 1000.0 if b >= 1_000_000_000_000 else b
                    rels = [a - bsec for a in abs_values]
                    if min(rels) >= -120 and (dur <= 0 or max(rels) <= dur + 300):
                        valid_base = bsec
                        break
                if valid_base is None:
                    # 没有合理基准时，以最早截图作为 0 秒起点，保证不把 Unix 时间戳直接交给 ffmpeg
                    valid_base = min(abs_values)
                    logger.warning("未找到课程开始基准时间，绝对截图时间戳以最早截图为 0 秒换算")
                baseline = valid_base
            logger.info("sub_id=%s 截图时间字段为绝对时间戳，已按基准 %.0f 换算为相对秒", sub_id, baseline or 0)

        snapshots: list[Snapshot] = []
        for p in parsed:
            v = p["raw"]
            item_mode = mode
            if mode == "mixed":
                item_mode = "absolute" if v >= 1_000_000_000 else "relative_sec"
            rel = self._normalize_snapshot_time(v, baseline, item_mode)
            if rel < -1:
                continue
            rel = max(0.0, rel)
            if duration_sec is not None and duration_sec > 0:
                if rel > duration_sec + 5:
                    continue
                rel = min(rel, float(duration_sec))
            # 整数秒保持整数显示
            rel_out: float = int(round(rel)) if abs(rel - round(rel)) < 1e-6 else round(rel, 3)
            snapshots.append(Snapshot(relative_sec=float(rel_out), img_url=p["url"], raw_time=v, time_mode=item_mode))
        snapshots.sort(key=lambda s: s.relative_sec)
        dedup: list[Snapshot] = []
        seen_sec = set()
        for s in snapshots:
            if s.relative_sec in seen_sec:
                continue
            seen_sec.add(s.relative_sec)
            dedup.append(s)
        return dedup

    # ---- API: AI 字幕 -----------------------------------------------------
    def _subtitle_cache_path(self, sub_id: str) -> Path:
        cache_cfg = self.cfg.get("cache") or {}
        cache_dir = resolve_under(self.base_dir, cache_cfg.get("dir") or "cache")
        return cache_dir / "subtitles" / f"{sub_id}.json"

    def _read_subtitle_cache(self, sub_id: str, duration_sec: Optional[float]) -> Optional[list[SubtitleItem]]:
        cache_cfg = self.cfg.get("cache") or {}
        if not cache_cfg.get("subtitles", True):
            return None
        path = self._subtitle_cache_path(sub_id)
        if not path.exists():
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                obj = json.load(f)
            if str(obj.get("sub_id")) != str(sub_id):
                return None
            saved_dur = _safe_float(obj.get("duration_sec"), 0.0)
            items = obj.get("items") or []
            fetched_at = _safe_float(obj.get("fetched_at"), 0.0)
            if duration_sec and saved_dur and abs(saved_dur - duration_sec) > 90:
                return None
            if not items and time.time() - fetched_at > 6 * 3600:
                return None
            out = [SubtitleItem(_safe_float(x.get("start_sec")), _safe_float(x.get("end_sec")), str(x.get("text") or "")) for x in items if isinstance(x, dict)]
            return out
        except Exception as exc:
            logger.debug("读取字幕缓存 %s 失败: %s", path, exc)
            return None

    def _write_subtitle_cache(self, sub_id: str, duration_sec: Optional[float], items: list[SubtitleItem], source: str) -> None:
        cache_cfg = self.cfg.get("cache") or {}
        if not cache_cfg.get("subtitles", True):
            return
        path = self._subtitle_cache_path(sub_id)
        payload = {
            "sub_id": str(sub_id),
            "duration_sec": float(duration_sec or 0),
            "fetched_at": time.time(),
            "source": source,
            "count": len(items),
            "items": [x.to_dict() for x in items],
        }
        try:
            save_json_atomic(path, payload)
        except Exception as exc:
            logger.warning("写字幕缓存 %s 失败: %s", path, exc)

    @staticmethod
    def _parse_transcript_blocks(j: Any) -> list[SubtitleItem]:
        if not isinstance(j, dict):
            return []
        # 结构: {code:0, total:1, list:[{all_content:[{BeginSec,EndSec,Text}], trans_content:[...]}]}
        blocks: list[Any] = []
        if isinstance(j.get("list"), list):
            blocks.extend(j["list"])
        if isinstance(j.get("data"), dict) and isinstance(j["data"].get("list"), list):
            blocks.extend(j["data"]["list"])
        items: list[SubtitleItem] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            arr = block.get("all_content")
            if not isinstance(arr, list) or not arr:
                arr = block.get("trans_content")
            if not isinstance(arr, list):
                continue
            for el in arr:
                if not isinstance(el, dict):
                    continue
                text = str(el.get("Text") if el.get("Text") is not None else (el.get("text") if el.get("text") is not None else el.get("content", ""))).strip()
                if not text:
                    continue
                start = _safe_float(el.get("BeginSec", el.get("begin_sec", el.get("start_sec", el.get("start")))), 0.0)
                end = _safe_float(el.get("EndSec", el.get("end_sec", el.get("end_sec", el.get("end")))), start)
                items.append(SubtitleItem(start, end, re.sub(r"\s+", " ", text)))
            if items:
                break  # all_content 与 trans_content 内容相同，取其一即可
        return items

    @staticmethod
    def _normalize_subtitle_items(items: list[SubtitleItem], duration_sec: Optional[float]) -> list[SubtitleItem]:
        if not items:
            return []
        max_raw = max(max(i.start_sec, i.end_sec) for i in items)
        # 毫秒 -> 秒 兜底（个别课次字段单位不同）
        if duration_sec and duration_sec > 0 and max_raw > max(duration_sec * 20, 200_000):
            items = [SubtitleItem(i.start_sec / 1000.0, i.end_sec / 1000.0, i.text) for i in items]
        elif max_raw > 1_000_000_000:
            # 绝对 Unix 秒（极少见）：以最早时间作为 0 秒，避免把绝对时间直接用于定位
            base = min(i.start_sec for i in items)
            items = [SubtitleItem(max(0.0, i.start_sec - base), max(0.0, i.end_sec - base), i.text) for i in items]
        out: list[SubtitleItem] = []
        for it in items:
            s = max(0.0, float(it.start_sec))
            e = max(s, float(it.end_sec))
            if duration_sec and duration_sec > 0:
                if s >= duration_sec:
                    continue
                e = min(e, float(duration_sec))
            if e <= s:
                e = s + 0.1
            out.append(SubtitleItem(round(s, 3), round(e, 3), it.text))
        out.sort(key=lambda x: (x.start_sec, x.end_sec))
        # 去掉完全重复项
        dedup: list[SubtitleItem] = []
        seen = set()
        for it in out:
            key = (it.start_sec, it.end_sec, it.text)
            if key in seen:
                continue
            seen.add(key)
            dedup.append(it)
        return dedup

    def _fetch_subtitles_transcript(self, sub_id: str, cid: str) -> list[SubtitleItem]:
        path = self.cfg["endpoints"]["transcript"]
        data = self._get_json(self.yjapi_base_url, path, params={"sub_id": str(sub_id), "format": "json"})
        if isinstance(data, dict) and data.get("code") not in (0, "0", 200, "200", None):
            raise ApiError(f"AI 字幕接口返回失败 code={data.get('code')} msg={data.get('msg')}")
        return self._parse_transcript_blocks(data)

    def _fetch_subtitles_danmu(self, sub_id: str, cid: str, duration_sec: float) -> list[SubtitleItem]:
        """兜底：按 30 秒窗口请求 search?sub_id=...&sort=play_time&start=...&end=...（HAR 中观测到的分页步长）。"""
        path = self.cfg["endpoints"]["danmu_search"]
        window = float(self.cfg.get("http", {}).get("danmu_window_sec", 30) or 30)
        if duration_sec <= 0:
            return []
        items: list[SubtitleItem] = []
        start = 0.0
        while start < duration_sec:
            end = min(duration_sec, start + window)
            data = self._get_json(
                self.base_url, path,
                params={"sub_id": str(sub_id), "sort": "play_time", "start": int(start), "end": int(end)},
                headers={"Referer": self._livingroom_referer(cid, str(sub_id))},
            )
            rows: list[Any] = []
            if isinstance(data, dict):
                for key in ("list", "result", "data", "rows"):
                    val = data.get(key)
                    if isinstance(val, list):
                        rows = val
                        break
                    if isinstance(val, dict):
                        for k2 in ("list", "data", "rows", "items"):
                            if isinstance(val.get(k2), list):
                                rows = val[k2]
                                break
                    if rows:
                        break
            for row in rows:
                if not isinstance(row, dict):
                    continue
                text = str(row.get("content") or row.get("text") or row.get("msg") or row.get("message") or "").strip()
                if not text:
                    continue
                st = _safe_float(row.get("play_time", row.get("start", row.get("time", start))), start)
                if st > 1_000_000_000:
                    st = st - (min(i.start_sec for i in items) if items else st)
                dur = _safe_float(row.get("duration", row.get("end", 0)), 0) - st
                if dur <= 0 or dur > 120:
                    dur = 3.0
                items.append(SubtitleItem(st, st + dur, re.sub(r"\s+", " ", text)))
            start = end
        return items

    def get_subtitles(self, sub_id: str, duration_sec: Optional[float] = None, course_id: Optional[str] = None, *, force_refresh: bool = False) -> list[SubtitleItem]:
        """自动拉取整节课全部 AI 字幕，返回按开始时间升序的 (start_sec, end_sec, text)。

        优先全量接口 `search-trans-result?sub_id=...&format=json`（一次返回整节 all_content）；
        若失败/为空，再回退到按 30 秒时间片分页的 `danmu/search` 接口。支持本地 JSON 缓存
        `cache/subtitles/{sub_id}.json`，避免重复请求。
        """
        cid = self._resolve_course_id(course_id)
        dur = float(duration_sec) if duration_sec else None
        if not force_refresh:
            cached = self._read_subtitle_cache(str(sub_id), dur)
            if cached is not None:
                logger.debug("sub_id=%s 字幕命中缓存（%d 条）", sub_id, len(cached))
                self.last_subtitle_source = "cache"
                return self._normalize_subtitle_items(cached, dur)

        items: list[SubtitleItem] = []
        source = "transcript"
        primary_err: Optional[Exception] = None
        try:
            items = self._fetch_subtitles_transcript(str(sub_id), cid)
        except AuthError:
            raise
        except Exception as exc:
            primary_err = exc
            logger.warning("sub_id=%s 全量字幕接口失败，将尝试时间片兜底: %s", sub_id, exc)

        if not items:
            fallback_dur = dur or 0.0
            if fallback_dur > 0:
                try:
                    items = self._fetch_subtitles_danmu(str(sub_id), cid, fallback_dur)
                    source = "danmu"
                except AuthError:
                    raise
                except Exception as exc:
                    if primary_err and not isinstance(primary_err, ApiError):
                        raise
                    logger.warning("sub_id=%s 字幕时间片兜底接口也失败: %s", sub_id, exc)
        if not items and primary_err and not isinstance(primary_err, ApiError):
            logger.warning("sub_id=%s 字幕获取为空: %s", sub_id, primary_err)

        normalized = self._normalize_subtitle_items(items, dur)
        self._write_subtitle_cache(str(sub_id), dur, normalized, source)
        self.last_subtitle_source = source
        return normalized

    # ---- 通用资源下载 -----------------------------------------------------
    def download_bytes(self, url: str, *, headers: Optional[dict] = None, timeout: Optional[float] = None) -> bytes:
        """直连下载图片等静态资源（同样绕过代理）。"""
        req_headers = {"Referer": f"{self.base_url}/", "Origin": self.base_url}
        if headers:
            req_headers.update(headers)
        gen = self._login_generation
        auth_retried = False
        while True:
            try:
                resp = self.session.get(url, headers=req_headers, timeout=timeout or self.timeout)
            except requests.RequestException as exc:
                raise ApiError(f"下载资源失败 {url}: {exc}") from exc
            if resp.status_code in (401, 403) and not auth_retried:
                self.refresh_login(seen_generation=gen)
                auth_retried = True
                continue
            if resp.status_code >= 400:
                raise ApiError(f"下载资源失败 HTTP {resp.status_code} {url}")
            return resp.content
