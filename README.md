# zju-demo-extractor

自动扫描浙江大学智云课堂（`classroom.zju.edu.cn`）整学期课程回放，结合：

- **PPT 时间轴截图的视觉识别**（黑底终端 / IDE）
- **AI 语音字幕的语义校准与白底实操兜底**

定位老师演示 Demo 的时间区间，并通过 `ffmpeg` **远程 HTTP Range 无损切片**（只下载目标片段，绝不整片下载）生成可直接用于复习的 MP4 与 Obsidian 友好的结构化 Markdown 索引。

本仓库目标课程：**计算机系统Ⅱ（卢立、申文博、刘海风）**，`course_id=86797`，2026 秋冬学期共 32 节。

## 在线观看与下载

- **在线观看（GitHub Pages）**：<https://escape-Victor.github.io/zju-demo-extractor/>
- **GitHub 仓库**：<https://github.com/escape-Victor/zju-demo-extractor>
- **Release 下载页**：<https://github.com/escape-Victor/zju-demo-extractor/releases/tag/semester-2026-fall>

完整离线合集 zip 约 **5.67 GiB（6.08 GB）**，超过 GitHub 单个 Release 资源 2 GiB 的上限，因此按 3 卷拆分放在 Release 附件中（每卷约 1.89 GiB）：

- `zju-cs2-demo-collection-2026-fall.zip.001`（2,028,318,505 字节）
- `zju-cs2-demo-collection-2026-fall.zip.002`（2,028,318,505 字节）
- `zju-cs2-demo-collection-2026-fall.zip.003`（2,028,318,503 字节）

合并还原（三卷下载到同一目录后执行）：

```powershell
# Windows PowerShell 7+ / cmd 均可使用 copy /b
cmd /c copy /b zju-cs2-demo-collection-2026-fall.zip.001+zju-cs2-demo-collection-2026-fall.zip.002+zju-cs2-demo-collection-2026-fall.zip.003 zju-cs2-demo-collection-2026-fall.zip
# macOS / Linux
cat zju-cs2-demo-collection-2026-fall.zip.00{1,2,3} > zju-cs2-demo-collection-2026-fall.zip
```

合并后的完整 zip 大小 6,084,955,513 字节，SHA256：`1a788fdd223240d6998f4c926de006560ae159c6d7a306e56246b1c601272e46`（`sha256sum` / `Get-FileHash -Algorithm SHA256` 可校验）。

解压后打开 `计算机系统Ⅱ_Demo合集/index.html` 即可离线观看全部 92 个片段（页面内嵌 CSS/JS，无外部依赖）。Release 中同时提供 92 个单片段 MP4（`v_<sub_id>_<片段号>.mp4`），在线页面在 `*.github.io` 域名下会自动把视频源切换到这些 Release 资源，本地解压 zip 时则使用包内相对路径 `videos/`。GitHub Pages 仅托管 `index.html` 与 92 张缩略图（约 10 MB），页面自动检测 `github.io` 域名并使用在线视频地址。

---

## 验收结果速览（2026-12-23 实测）

| 验收项 | 结果 |
| --- | --- |
| 1. HAR 解析 | 自动发现 4 类真实接口并生成 `config.json`；`sub_id=2036612` 的视频流、81 张截图（`created_sec` 为相对秒 2–5807s）、843 段 AI 字幕（`list[0].all_content[]`）全部提取成功 |
| 2. 单课 Dry-Run | `scan --sub-id 2036612`：截图 81 张、字幕 819 条（裁剪到 5983s 后）、**1 个区间**：`51:04-55:15`（`subtitle_suspect`，`dark_ratio=0.194`，`edge_density=0.099`，关键词命中 9 次 / 7 条字幕，标签 `代码_function`）；普通浅色 PPT 未被误判 |
| 3. 单片段切片 | 对上述第一个命中区间加 `--include-suspect` 远程切片：输出 **1920×1080 / H.264 + AAC**，时长 **251.117s**（期望 251.0s，误差 **+0.12s**，远小于 ±5s 关键帧容差），**49.52 MB**（原片 1236.0 MB，仅约 4.0%）；再次运行切片直接命中 `ffprobe` 续跑校验并跳过 |
| 4. 整学期就绪 | 整学期 `scan --course-id 86797`：32 节中 29 节已生成回放并完成检测，3 节尚未生成回放自动跳过；共检出 **92 个区间**（`visual` 11 / `visual+subtitle` 40 / `subtitle_suspect` 41），生成完整 `manifest.json` 与 `demo_index.md` |
| 5. 整学期切片 + 离线 HTML 合集 | 92 个区间全部远程无损切片完成（**92/92**，1920×1080 H.264 + AAC，共 **5.66 GB**）；已生成可离线播放的 `index.html` 与 **`计算机系统Ⅱ_Demo合集.zip`（5.67 GB，仅 index.html + 92 个 MP4 + 92 张缩略图，无源码/配置文件）**；每张卡片标注上课日期/节次、具体钟点（按 `begin_time` 换算）、视频内位置与主题概括，支持搜索与「推荐 Demo 51 / 白底兜底 41 / 全部 92」筛选 |

> 关于 `sub_id=2036612` 的命中类型：这一节是理论课，没有黑底终端；但 51:19–54:45 老师在浏览器里打开 Bootlin 的 `semaphore.c` 逐行讲代码。该段字幕在 60 秒内命中 `代码`×5 + `function`×1，因此被正确标记为白底实操兜底 `subtitle_suspect`。`slice` 默认跳过 suspect，验收切片时使用了 `--include-suspect`。
>
> 关于视频流的重要说明：实测该课程**所有 29 节已生成回放的 `get-sub-info` 都只返回一路 `video_list[0]`（type=3）**，`playurl`/`save_playback` 全部指向同一个 1920×1080 教室录播 MP4（教师 + 投影画面），接口并未暴露独立的“电脑桌面录屏”流。PPT/桌面截图来自独立的 `ai3` 截图接口，所以 `2036612` 切片画面是教室录播（投影上是当堂 PPT/板书），并非高清桌面源码录屏。客户端已实现多路流命名评分：若接口在 `video_list` / `segment_video_list` 中返回 `ppt_list`、`screen_list`、`desktop`、`vga`、`电脑`、`桌面` 等流，会自动优先选择桌面流并排除 `teacher_list`/`camera`/`摄像头`。HAR 中也确认没有第二路流。

---

## 目录结构

```text
zju-demo-extractor/
├── requirements.txt
├── .gitignore                 # 忽略 session.har / config.json / cache/ / output/ / .tools/ 等
├── config.example.json        # 可提交的配置模板（无任何真实凭据）
├── README.md
├── scripts/
│   └── inspect_har.py         # 阶段一：解析 HAR 自动发现 API/Schema 并生成 config.json
└── src/
    ├── __init__.py
    ├── cli.py                 # CLI 入口 (inspect / scan / slice / run)
    ├── api_client.py          # 智云课堂 API、登录态刷新、字幕缓存、VOD t 鉴权
    ├── detector.py            # 多模态 Demo 区间检测（暗色像素 + 边缘/工作区过滤 + 字幕融合）
    ├── slicer.py              # FFmpeg 远程无损切片 + 断点续传 + auth_key/网络重试 + concat
    ├── reporter.py            # 生成 Obsidian 友好的 demo_index.md 与 manifest.json
    └── exporter.py            # 生成离线可播放 HTML 合集，并把 index.html + MP4 + 缩略图打成 zip（不含源码）
```

运行时生成（均已 gitignore）：

```text
config.json                                  # 含登录 Cookie/账号密码，切勿提交
cache/thumbs/<sub_id>/<sec>.jpg              # 截图缓存
cache/subtitles/<sub_id>.json                # AI 字幕 JSON 缓存
output/<course_name>/manifest.json           # 完整检测结果（可手动删改后再 slice）
output/<course_name>/demo_index.md           # 人工抽检索引
output/<course_name>/thumbs/<sub_id>/*.jpg   # 代表缩略图副本（相对索引路径）
output/<course_name>/clips/<sub_id>/*.mp4    # 切片（及可选 concat 合集）
output/<course_name>_Demo合集/               # export 生成的离线 HTML 站点目录（index.html + videos + thumbs）
output/<course_name>_Demo合集.zip            # 最终交付 zip（只含 HTML/MP4/缩略图，不含源码）
```

> 本地生成目录：`output/计算机系统Ⅱ_Demo合集.zip`（5.67 GB）与 `output/计算机系统Ⅱ_Demo合集/`；在线版本为 GitHub Pages（`docs/` 目录），完整分卷 zip 与 92 个独立 MP4 位于 GitHub Release。

---

## 环境与安装

- Python **3.10+**
- 依赖仅通过 `pip` + `requirements.txt` 管理（不使用 Docker / uv / conda yml）

```powershell
python -m pip install -r requirements.txt
```

依赖：`requests`、`certifi`、`Pillow`、`numpy`。

- 外部依赖：`ffmpeg`、`ffprobe`（需支持 HTTPS、`-headers`、`-ca_file`、`-c copy`、`-movflags +faststart`）。
- 程序按以下顺序查找 `ffmpeg`/`ffprobe`：
  1. `config.json` 中 `slicer.ffmpeg` / `slicer.ffprobe`（显式路径或命令名）
  2. 项目本地 `.tools/ffmpeg/bin/`（本机 PATH 原本没有 ffmpeg，因此下载了 FFmpeg 9.1 essentials 到 `.tools/`，二进制已被 gitignore）
  3. 系统 `PATH`
- 若你的机器上 `ffmpeg` 已在 `PATH`，保持 `config.example.json` 的默认值 `"ffmpeg"` / `"ffprobe"` 即可。

### 代理绕过

- 所有 `*.zju.edu.cn` API / 图片请求均使用 `requests.Session` 且 `session.trust_env = False`、`session.proxies = {}`，**不会**经过系统或环境变量中的 `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`（含本机 `127.0.0.1:7897` 等）。
- `ffmpeg` 子进程环境会删除所有名称包含 `proxy` 的变量（不区分大小写）；同时 `ffmpeg` 命令行**不传** `-http_proxy`。

---

## 阶段一：HAR 接口自发现结论

运行：

```powershell
python scripts/inspect_har.py --har session.har
# 或通过 CLI：
python -m src.cli inspect --har session.har
# 如需解析多个 HAR 文件：
python scripts/inspect_har.py --har session.har session2.har
```

`session.har` 应为包含回放页请求的完整 HAR；脚本不会猜测接口，而是从真实请求/响应中定位并打印证据：

| 项目 | 发现结果 |
| --- | --- |
| 鉴权头 | Chrome 导出的 HAR 已脱敏，**没有 Cookie / Authorization**；仅含 `Referer: https://classroom.zju.edu.cn/`、`Origin: https://classroom.zju.edu.cn`、`User-Agent`。`inspect` 会提示缺失并保留 `config.json` 中已有的凭据 |
| 自动登录 | 实测接口仅依赖 Cookie。`inspect --login` / `scan` 会在 403 时自动走 `tgmedia.cmc.zju.edu.cn -> yjapi casapi -> ZJUAM OAuth` 登录：账号 + 前端 **raw RSA** 加密密码（注意不是标准 PKCS#1 v1.5），成功后把 `.zju.edu.cn` Cookie 写回本地 `config.json` 并自动刷新 |
| 整学期课表 | `GET https://yjapi.cmc.zju.edu.cn/courseapi/v2/course/catalogue?course_id=86797` → `result.data[]`，字段 `sub_id/title/start_at/lecturer_name/status`，共 32 节 |
| 单节详情 / 视频流 | `GET https://classroom.zju.edu.cn/courseapi/v3/portal-home-setting/get-sub-info?course_id=86797&sub_id=...`；时长 `data.duration`（5983s）；流地址 `data.content.save_playback.contents`，与 `data.video_list["0"].preview_url`、`data.playurl["0"]` 等一致；流选择优先显式桌面/PPT 命名，其次 `save_playback.contents` |
| PPT 截图列表 | `GET https://classroom.zju.edu.cn/pptnote/v1/schedule/search-ppt?course_id=86797&sub_id=2036612&page=1&per_page=100` → `total=81`；每项 `content` 是 JSON 字符串，含 `pptimgurl`；时间字段 `created_sec` 与 `content.created` 均为**相对视频开头的秒数**（2, 60, 128, …, 5807），**不是 Unix 时间戳**。截图文件名中的 `1797916879000` 只是毫秒时间戳命名，不用于定位。若接口返回绝对时间戳，客户端会用 `begin_time`/`start_at` 自动换算为相对秒（见 `api_client.py`） |
| AI 字幕（主） | `GET https://yjapi.cmc.zju.edu.cn/courseapi/v3/web-socket/search-trans-result?sub_id=2036612&format=json` → `list[0].all_content[]`，字段 `BeginSec/EndSec/Text/TransText`，共 843 段（3–6133s），**整节一次全量返回，无分页** |
| 时间段兜底接口 | `GET /courseapi/v2/danmu/search?sub_id=...&sort=play_time&start=0&end=30...`，HAR 中观测到 **30s 步长**分片、`pageSize=5000`，但返回为空（该接口是弹幕/备用，不是 AI 字幕主来源）。`api_client.get_subtitles` 仅在主接口失败时按 30s 分片兜底 |
| VOD 播放鉴权 `t` | 只有 `auth_key` 的直链会被 CDN 返回 **403**；浏览器实际请求还带有 `t=<user_id>-<unix_ts>-<md5(pathname + user_id + tenant_id + unix_ts)>`。`user_id` 来自 `/userapi/v1/infosimple` 的 `params.id`（724885），`tenant_id=112`。`api_client.get_fresh_stream_url` 每次实时生成新鲜 `t` 与 `auth_key` |

`inspect` 会生成/更新 `config.json` 的 `endpoints`、`auth.headers`、`auth.user_id`、`course_id`、`course_name` 等字段；已有登录 Cookie 与自定义阈值不会被覆盖。

---

## 配置说明（`config.example.json`）

复制为 `config.json` 后按需修改（或直接由 `inspect` 生成）：

```powershell
Copy-Item config.example.json config.json
python -m src.cli inspect --har session.har --login
```

凭据也可不写入配置，改用环境变量 `ZJU_USERNAME` / `ZJU_PASSWORD`（`inspect --login` 同样读取）。

主要字段：

| 字段 | 说明 |
| --- | --- |
| `auth.headers` | `User-Agent` / `Referer` / `Origin` / `Cookie`（可选）/ `Authorization`（可选）；`auth.cookies` 保存登录 Cookie 列表；`auth.user_id` 用于 VOD `t` |
| `login` | 统一身份认证入口与账号密码（`config.json` 已被 `.gitignore` 忽略） |
| `detector.dark_ratio_threshold` | 暗色像素占比阈值，默认 `0.45`，可由 `--dark-ratio` 覆盖 |
| `detector.dark_pixel_threshold` | 暗色像素灰度阈值，默认 `60` |
| `detector.edge_gradient_threshold` / `min_edge_density` | 相邻像素差分阈值（20）与最小边缘密度（`0.02`）：剔除全黑过渡页/关机屏/低细节暗色 PDF |
| `detector.center_crop` / `min_center_dark_ratio` | 中心工作区裁切（8%–92%）与最小暗色占比 `0.45`：剔除只有黑边或深色标题栏的 PPT |
| `detector.max_bright_ratio` | 亮像素（>160）占比上限 `0.33`：剔除“浅色 PPT 中嵌入了终端截图 / 黑边 PPT”这类半亮半暗画面 |
| `detector.max_blue_banner_ratio` | 强蓝色主导像素占比上限 `0.04`：剔除带蓝色页眉的暗色网页（实验指导网站）和彩色视频画面 |
| `detector.merge_gap_sec` | 命中区间合并间隔，默认 `90s`（写代码时短暂切回 PPT） |
| `detector.min_cluster_duration_sec` | 合并后区间最小总时长，默认 `20s`，过滤孤立瞬时黑屏 |
| `detector.min_visual_run_sec` / `max_visual_shot_span_sec` | 过滤极短（<6s）的孤立视觉命中；单张截图跨度 >1200s 时不作为视觉证据（真实终端演示通常 10 分钟内，阈值放宽到 20 分钟） |
| `detector.buffer_start_sec` / `buffer_end_sec` | 前后缓冲，默认 `15s` / `30s`；缓冲后重叠的区间再次合并 |
| `detector.suspect.*` | 字幕兜底：`window_sec=60`、`min_hits=3`、`min_hit_items=3`、`min_distinct_keywords=2`、`auto_slice=false`、`max_shot_span_sec=300` |
| `detector.demo_keywords` | 可配置 Demo 关键词表（高信号词，避免“程序/执行/输出”等泛词造成误报） |
| `slicer.ffmpeg` / `ffprobe` | 可执行文件路径或命令名 |
| `slicer.ca_file` | 默认 `"auto"`：使用 `certifi` 的 CA 证书包。FFmpeg 静态构建（GnuTLS）在本机可能不信任 TrustAsia 中间证书而报 `Peer certificate failed verification`；使用 `-ca_file` 既保留 TLS 校验又可正常连接（无需 `-tls_verify 0`） |
| `slicer.rw_timeout_sec` | FFmpeg 网络读写超时（默认 45s，作为 `-rw_timeout` 传入），避免 CDN 连接偶发卡死时无限等待；非零退出会自动刷新签名 URL 后重试最多 2 次 |
| `slicer.workers` / `min_valid_size_bytes` | 默认 2 并发；续跑有效性门槛 102400 bytes（>100KB 且含视频流） |
| `output` | 输出目录模板：`output/{course_name}`、`clips/{sub_id}`、`thumbs/{sub_id}` |
| `cache` | 缓存目录与开关（缩略图、字幕 JSON） |

---

## 命令行用法

所有命令通过 `python -m src.cli` 调用（若系统没有 `python` 命令，请替换为你的解释器绝对路径，例如本机为 `C:\Users\31552\miniconda3\python.exe`）。

### 1. inspect：HAR 接口体检 + 生成配置

```powershell
# 仅解析 HAR，生成 config.json（不覆盖已有登录凭据）
python -m src.cli inspect --har session.har

# 解析后立即自动登录并把 Cookie 写入 config.json（账号可用 --username/--password 或环境变量）
python -m src.cli inspect --har session.har --login
```

### 2. scan：只拉元数据/截图/字幕，不下载视频

```powershell
# 单课验收（course_id 默认取 config.json 的 86797）
python -m src.cli scan --sub-id 2036612

# 整学期扫描
python -m src.cli scan --course-id 86797

# 自定义暗色阈值 / 输出目录
python -m src.cli scan --course-id 86797 --dark-ratio 0.45 --output-dir output/我的实验
```

- 并发下载缩略图到 `cache/thumbs/<sub_id>/`（默认 6 线程），字幕写入 `cache/subtitles/<sub_id>.json`；重复扫描/补扫直接命中缓存。
- 计算视觉特征并执行区间合并/缓冲/字幕兜底，写出 `manifest.json` 与 `demo_index.md`，并在终端打印每个命中区间的来源、暗色占比、关键词命中数与字幕摘要。
- 实测：本机首次整学期（29 节有回放）扫描约 1 分钟；缩略图/字幕缓存已热时约 **17.5 秒**。

### 3. slice：按 manifest 实时刷新签名 URL 并远程无损切片

```powershell
# 单课验收：2036612 的唯一命中是 subtitle_suspect，需 --include-suspect
python -m src.cli slice --manifest "output/计算机系统Ⅱ/manifest.json" --sub-id 2036612 --include-suspect --workers 1

# 整学期默认切片（只切 visual / visual+subtitle，跳过 suspect；支持中断后续跑）
python -m src.cli slice --manifest "output/计算机系统Ⅱ/manifest.json" --workers 2

# 额外生成单节课内多个片段的合集
python -m src.cli slice --manifest "output/计算机系统Ⅱ/manifest.json" --workers 2 --concat

# 把 suspect 也切出来（人工复核后）
python -m src.cli slice --manifest "output/计算机系统Ⅱ/manifest.json" --workers 2 --include-suspect --concat
```

- 支持手动删改 `manifest.json` 后再切：可删除整个 interval、修改 `start_sec`/`end_sec`/`clip_relpath`、或给 interval 加 `"skip": true` / `"enabled": false`。
- 切片前用 `ffprobe` 校验目标：已存在、大小 >100KB 且含视频流 → 跳过（断点续跑）。
- 默认并发 `workers=2`；`--sub-id` 可只处理某一节。
- 失败任务写回 `manifest.json` 的 `clip_status="failed"` 与 `clip_error`，Markdown 中同步显示，不中断其它片段。

### 4. run：串联 scan + slice

```powershell
# 单课串联（2036612 需要 --include-suspect；已存在的有效切片会自动复用）
python -m src.cli run --sub-id 2036612 --include-suspect --workers 1

# 整学期全自动
python -m src.cli run --course-id 86797 --workers 2
python -m src.cli run --course-id 86797 --workers 2 --include-suspect --concat
```

> 整学期 `run` 会切片所有非 suspect 区间（当前检测结果 51 个），请先看 `demo_index.md` 人工抽检，或直接 `slice --sub-id ...` 按需切片。`--output-dir` 可用于把验收/试跑产物写到其它目录。

### 5. export：导出离线 HTML 合集 + MP4 的 zip（zip 内不含源码）

```powershell
# 先切完全部片段（含白底兜底；若只要推荐 Demo 则去掉 --include-suspect）
python -m src.cli slice --manifest "output/计算机系统Ⅱ/manifest.json" --workers 2 --include-suspect

# 生成可离线浏览的网页目录，并打成 zip；同时生成 GitHub Pages 轻量目录（在线视频指向 Release）
python -m src.cli export --manifest "output/计算机系统Ⅱ/manifest.json" `
  --site-dir "output/计算机系统Ⅱ_Demo合集" --zip "output/计算机系统Ⅱ_Demo合集.zip" `
  --pages-dir "output/_gh_pages" `
  --online-base-url "https://github.com/escape-Victor/zju-demo-extractor/releases/download/semester-2026-fall/"
```

- `--online-base-url`：在线视频资源前缀。生成的 HTML 会为每个视频写入 `data-online-src`；当页面通过 `*.github.io` 访问时自动切换为 Release 视频地址，本地解压 zip 打开时继续使用相对路径 `videos/`。
- `--pages-dir`：额外输出仅含 `index.html` + `thumbs/` + `.nojekyll` 的 GitHub Pages 目录（约 10 MB，不含 MP4）。

生成结果：

```text
output/
├── 计算机系统Ⅱ/                         # scan / slice 产物（manifest、索引、clips）
├── 计算机系统Ⅱ_Demo合集/                # 解压即用的站点目录
│   ├── index.html                        # 自包含 CSS/JS，双击即可离线播放，无任何外链
│   ├── videos/<sub_id>/<片段号>.mp4      # 每个 Demo 片段，可直接播放
│   └── thumbs/<sub_id>/<秒>.jpg          # 视频封面缩略图
└── 计算机系统Ⅱ_Demo合集.zip             # zip 顶层目录 = 计算机系统Ⅱ_Demo合集/
```

> 不传 `--site-dir` / `--zip` 时，两者默认生成在 manifest 所在目录（`output/计算机系统Ⅱ/`）下。

- **zip 内只有 `index.html`、`videos/`、`thumbs/`，不含任何 Python/JS 源码文件或凭据**。
- 前端页面参考 [chris-skills · de-ai-ui](https://github.com/tinydesign-wq/chris-skills)（作者：吴哲轩Chris）的四步规范重构：所有外边距/模块/卡片间距统一到 8px 栅格；去掉蓝紫渐变与发光描边，改为中性灰画布（`#F5F5F7`）+ 白色卡片 + 单一主色（`#1F5BD8`，仅用于激活态与核心数字）；卡片圆角 14px、控件 10px、标签 6px；0 个装饰 Emoji，仅保留 1.5px 等线宽内联 SVG 图标（搜索、外链、下载、合集标识）；所有数字/时间使用 `tabular-nums`；页面文案精简为客观业务描述。
- 网页顶部可按「推荐 Demo / 白底兜底 / 全部」筛选，支持按主题、关键词、日期、主讲搜索，以及按课次下拉筛选。
- 每张片段卡片包含：
  - 可直接播放的 MP4（`preload="none"`，点击播放即从本地读取）
  - **上课时间**：日期（含星期）、节次、主讲
  - **具体时间点**：`HH:MM:SS – HH:MM:SS`（按每节课回放开始时间 `begin_time` + 片段起止秒数换算，并同时给出视频内位置 `MM:SS – MM:SS`）
  - **内容主题概括**：由片段核心区字幕抽取的关键词（含词频）+ 自动生成的主题标题与 1–2 句字幕要点；橙色卡片为 `subtitle_suspect` 兜底，含少量误报，请结合视频快速核对
  - 单独打开 MP4 / 下载此片段链接
- `export` 会自动调用 `get-sub-info` 为旧版 manifest 补全 `begin_time` 时间基准并写回 `manifest.json`；如果还有未切片片段会明确报错（可用 `--allow-missing` 忽略）。

---

## 检测算法（`detector.py`）

1. **缩略图获取**：并发下载（内存 + 可选缓存）每张 PPT/桌面截图，Pillow 转灰度后 NumPy 计算特征（分析宽度 480px）。
2. **视觉特征**：
   - `dark_ratio = mean(gray < 60)`，要求 `>= dark_ratio_threshold`（默认 0.45）。
   - `edge_density`：横/纵相邻像素差分超过 20 的像素占比（取均值），要求 `>= 0.02`。纯黑屏、关机屏、黑底加载页、低细节扫描件会被剔除。
   - `center_dark_ratio`：中心 8%–92% 工作区暗色占比，要求 `>= 0.45`。剔除只有黑边/深色标题栏的深色 PPT。
   - `bright_ratio`（灰度 >160 的亮像素占比）要求 `<= 0.33`：剔除“浅色 PPT + 黑边/内嵌终端截图”这类半亮画面。
   - `blue_banner_ratio` 要求 `<= 0.04`：剔除带大块蓝页眉的暗色实验指导网页、彩色视频画面（如抖音芯片讲解视频）。
   - `min_visual_run_sec=6`：视觉命中截图连续段自身跨度不足 6 秒的孤立帧不作为视觉证据；单张截图跨度超过 1200s 时也不作为证据。
3. **截图默认区间**：`[shot[i].sec, shot[i+1].sec]`，最后一张为 `[last.sec, min(last.sec + 60, duration)]`。
4. **字幕关键词融合**：
   - 关键词表见 `config.example.json`（终端、命令、代码、演示、跑一下、运行、编译、报错、debug、打印、函数、文件、gcc、python、bash、gdb、ssh、vim、shell、git、源码、源代码、编辑器、terminal、function）。
   - 区间内字幕命中关键词 → `visual+subtitle`；无命中 → `visual`。
5. **低置信度白底兜底（`subtitle_suspect`）**：
   - 滑动窗口 60s，窗口内需同时满足：关键词命中总数 `>=3`、命中字幕条目 `>=3`、不同关键词 `>=2`。
   - 把满足条件的高密度窗口映射到**非黑底**截图（`dark_ratio` 未达阈值，且单张截图跨度 `<=300s`），并要求该截图区间自身也包含 `>=3` 次命中、`>=2` 个不同关键词。
   - 例：2036612 在 51:19–54:45 讲解 Bootlin `semaphore.c`，60s 内 `function`×1 + `代码`×5（命中字幕 5 条），被标为 `subtitle_suspect`。
   - 默认不自动切片；`slice --include-suspect` 或配置 `suspect.auto_slice=true` 才会切。
6. **合并与平滑**：
   - 相邻命中区间间隔 `<= merge_gap_sec`（默认 90s）合并；支持写代码时短暂切回 PPT 看公式。
   - 过滤合并后总时长 `< min_cluster_duration_sec`（默认 20s）的孤立瞬时区间。
   - 前后缓冲：`start=max(0, start-15)`，`end=min(duration, end+30)`；缓冲后重叠的区间再次合并。
7. **自动命名与摘要**：
   - 按区间核心字幕的关键词词频取前 2–3 个高频词（第 3 个至少出现 2 次才加入，避免凑数），生成如 `代码_function` 的标签与安全文件名；无关键词命中时用最相关的一句字幕清洗成文件名。
   - 字幕摘要优先选命中最相关的 1–2 条字幕（清洗/截断后以 ` / ` 连接）。

---

## 切片实现（`slicer.py`）

核心命令（`ffmpeg` 子进程，`-ss` 在 `-i` 前、使用 `-t` 而非 `-to`）：

```text
ffmpeg -y -nostdin -ca_file <certifi cacert.pem> ^
  -headers "Origin: https://classroom.zju.edu.cn\r\nReferer: https://classroom.zju.edu.cn/\r\nUser-Agent: Mozilla/5.0 ...\r\n" ^
  -ss <start_sec> -t <clip_duration_sec> ^
  -i "<fresh_signed_mp4_url_with_auth_key_and_t>" ^
  -c copy -movflags +faststart -avoid_negative_ts make_zero ^
  "<output.part.mp4>"
```

- `-ca_file` 是输入协议选项（`slicer.ca_file="auto"` 时使用 `certifi.where()`），用于避免 FFmpeg GnuTLS 的 `Peer certificate failed verification`；若你的 FFmpeg 不需要它，可在配置里设 `"ca_file": "off"`。
- 输出先写 `<name>.part.mp4`，`ffprobe` 校验大小 `> min_valid_size_bytes` 且含视频流后再原子替换成目标文件；同时记录切片实际宽高、编码、音频、时长，时长偏差过大或缺少音频会告警。
- **auth_key 过期 / 网络异常重试**：ffmpeg 使用 `-rw_timeout 45s` 防止连接卡死；任意非零退出（包含 403/401 / `Server returned 4xx`、TLS/连接中断、ffmpeg 崩溃等）都会删除临时文件，调用 `fresh_url_callback(sub_id, course_id)`（实时 `get-sub-info` + 新 `t`）并重试，最多 2 次。实测无效签名 URL 第一次 403、自动刷新后第二次成功；整学期批量切片时个别 CDN 连接卡顿也通过该机制在续跑中恢复。
- **断点续跑**：启动时对每个目标文件做 `ffprobe` 校验，有效则直接跳过并复用，不重新下载；整学期 92 个片段中断后再次运行只处理未完成部分。
- **并发限制**：默认 `workers=2`（避免触发校园网 CDN 限流）。
- **`--concat`**：单节课有 ≥2 个有效切片时，使用 concat demuxer 无损拼接：
  ```text
  ffmpeg -y -nostdin -f concat -safe 0 -i <list.txt> -c copy -movflags +faststart -avoid_negative_ts make_zero concat_sub_<sub_id>.mp4
  ```
  输出同样经过 `ffprobe` 校验；已存在有效合集时跳过；Markdown 与 manifest 记录合集相对路径。
- **代理清空**：`clean_env_for_ffmpeg()` 在创建子进程前移除所有名称含 `proxy` 的环境变量。

### 为什么只下载了片段？

VOD 源文件 1236 MB（约 5983s），切片 `-ss 3064 -t 251` 输出 49.5 MB；ffmpeg 通过 HTTP Range 只请求 moov/关键帧及目标时间范围的数据，实测约 3 秒完成。`ffprobe` 读取结果为 1920×1080 H.264 + AAC，时长 251.117s（目标 251s，首帧关键帧对齐误差 +0.12s）。没有下载完整 MP4 再本地剪辑。

---

## 输出与人工抽检

`output/<course_name>/demo_index.md` 包含：

- YAML frontmatter（Obsidian 友好）：课程、生成时间、tags
- 概览与课次汇总表（32 节，含主讲、时长、区间数、来源统计）
- 每节详情表：`#`、`Demo 时间段 (MM:SS - MM:SS)`、时长、置信来源、暗色占比、代表缩略图（Markdown 图片 + 相对路径）、字幕摘要、切片视频相对路径与状态
- `subtitle_suspect` 片段附 `> [!warning]` callout，列出核心范围、关键词命中次数/字幕条数、高密度窗口
- 跳过/未生成回放的课次（如尚未上课的 2026-12-25、2026-12-29、2027-01-05）

`manifest.json` 是完整结构化检测结果，除区间外还保存每节课的截图特征（`shots`：暗色占比、边缘密度、中心暗色占比、亮像素/蓝横幅比例、是否视觉命中、未命中原因、原始截图 URL）、字幕高密度区、有效检测配置等，供复现、调参与手动删改后切片。

---

## 已知限制与人工抽检建议

- **只检测“黑底终端/IDE”**：白底实操只能靠高密度字幕兜底并标为 `subtitle_suspect`，精度有限（理论课上密集讨论“代码/编译/运行/文件”的浅色 PPT 也可能被标为 suspect）。这正是默认不自动切片、必须在 `demo_index.md` 中人工看缩略图复核的原因。
- **视觉误报**：休息时间播放的深色背景视频（如抖音芯片视频）、深色网页等可能满足暗色+边缘特征而被标为 `visual`；最终 HTML 中已将极少数此类片段标题明确标注为“非终端 Demo / 课堂视频 / 课间休息提示”，方便跳过。蓝页眉网页/浅色 PPT 内嵌终端等常见误报已由 `max_blue_banner_ratio`、`max_bright_ratio` 过滤。
- **整学期切片数据**：92 个片段共 5.66 GB（推荐 Demo 51 个 ≈ 4.3 GB，白底兜底 41 个 ≈ 1.3 GB）；zip 使用 store 方式打包视频（不再压缩，避免耗时且 MP4 本身已压缩）。批量切片时个别 CDN Range 连接会卡顿或返回异常小文件，已通过 `-rw_timeout` + 自动重试 + 断点续跑恢复（实测重跑后 92/92 全部成功）。
- **视频流内容**：如验收速览所述，本课程接口只返回教室录播流（教师+投影），没有单独的桌面流；桌面截图与录播画面可能不同步（例如老师在笔记本上看源码、投影仍是 PPT）。这是平台数据源限制，不是切片参数问题；manifest 保存了 `selected_stream_path` 与说明。
- **视频清晰度/语言**：录播为 1920×1080、~1.6 Mbps；AI 字幕存在识别噪声（如“线程”→“县城”），关键词表基于规范字段与真实字幕校准，可按课程自行增删 `demo_keywords`。
- **ZJUAM 登录风控**：若统一身份认证要求图形验证码，自动登录会明确报错；此时请在浏览器登录后导出包含 Cookie 的 HAR 并重跑 `inspect`（脚本会提取 Cookie），或手动写入 `config.json` 的 `auth.headers.Cookie` / `auth.cookies`。

---

## 安全与 `.gitignore`

- 已忽略：`session.har`、`session*.har`、`*.har`、`config.json`、`cache/`、`output/`、`.tools/`。
- 请勿提交 `config.json`（含 Cookie 与账号密码）或任何 HAR（含会话数据）。
- 日志与错误信息会对 `auth_key` 与 `t` 做脱敏；终端不会打印 Cookie 内容。

---

## 常见问题

- **`ffmpeg` 报 `Peer certificate failed verification`**：保持 `slicer.ca_file="auto"`（默认）或显式指定 PEM 证书路径；不要用 `-tls_verify 0` 关闭校验。
- **ffmpeg 报 `Server returned 403 Forbidden`**：确认 `config.json` 有 `auth.user_id`（运行 `inspect` 会写入）并让 `get_fresh_stream_url` 生成带 `t` 的直链；程序的自动刷新重试也会处理。
- **`scan` 显示某节 `unavailable`**：该节尚未下课/尚未生成回放（如未来课次），属正常跳过。
- **想重新抓取字幕/缩略图**：删除 `cache/subtitles/<sub_id>.json` 或 `cache/thumbs/<sub_id>/` 后重扫；或在 Python 中调用 `get_subtitles(..., force_refresh=True)`。
- **想重切某个片段**：删除目标 MP4 后重跑 `slice`；或在 `manifest.json` 给它加 `"skip": true` 跳过。
