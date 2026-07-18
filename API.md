# GPU FFmpeg 转码服务 — API 文档

把「造梦次元广告尾帧工作台」里所有高 CPU 负载的 ffmpeg 操作搬到 GPU 服务器上，
以 HTTP 接口暴露。服务在有 NVIDIA GPU 的机器上自动用 **h264_nvenc** 硬编码
（解码走 NVDEC），无 GPU 时自动回退 libx264 —— 同一镜像开发/生产通用。

- 交互式文档：服务起来后打开 `http://<host>:9000/docs`（Swagger UI，可直接试调）。
- 所有响应均为 JSON（`/v1/frame` 返回图片字节、`/v1/files/*` 返回文件流除外）。

## 目录

1. [快速开始](#快速开始)
2. [鉴权](#鉴权)
3. [通用概念：输入引用 / job 模型](#通用概念)
4. [接口一览与原管线函数映射](#接口一览)
5. [各接口详情](#各接口详情)
6. [部署（GPU 服务器）](#部署)
7. [业务侧接入示例（Python）](#业务侧接入示例)
8. [运维与调优](#运维与调优)

---

## 快速开始

```bash
# GPU 服务器上构建 + 运行
cd gpu-ffmpeg-service
docker build -t gpu-ffmpeg-service .
docker run -d --name gpu-ffmpeg --gpus all -p 9000:9000 \
  -e API_KEY=你的密钥 -v /data/gpu-ffmpeg:/data gpu-ffmpeg-service

# 验证
curl http://127.0.0.1:9000/healthz
curl -H 'X-API-Key: 你的密钥' http://127.0.0.1:9000/v1/capabilities
# GPU 正常时应返回 "video_encoder": "h264_nvenc", "gpu": {"available": true, ...}
```

一次典型调用（同步等待模式，两段视频加转场拼接）：

```bash
curl -H 'X-API-Key: 你的密钥' -H 'Content-Type: application/json' \
  -d '{"inputs":["https://.../a.mp4","https://.../b.mp4"],"transitions":["fade"]}' \
  'http://<host>:9000/v1/jobs/concat?sync=true&timeout=600'
# → {"status":"succeeded","result":{"files":[{"url":"/v1/files/<job_id>/concat.mp4",...}]}}
curl -H 'X-API-Key: 你的密钥' -o out.mp4 'http://<host>:9000/v1/files/<job_id>/concat.mp4'
```

## 鉴权

除 `/healthz` 外所有请求必须带请求头 `X-API-Key: <密钥>`，否则 401。

key 的来源优先级（启动日志会标明本次用的是哪种）：

1. 环境变量 `API_KEY`（生产推荐，显式注入）
2. `<DATA_DIR>/.api_key` 文件（首次启动自动生成一把随机 key 写入，权限 0600；重启复用，单实例零配置即可有鉴权）
3. 若 `<DATA_DIR>` 不可写（如只读挂载），退化为每次启动在内存里生成临时 key（重启会变）

env 未设时启动日志会 WARNING 一条并打印本次 key，方便运维捞。

**本服务面向内网业务，请勿直接暴露公网**（接口会按调用方给的 URL 拉取文件）。

## 通用概念

### 媒体输入引用

所有接口里的媒体输入参数（`input` / `inputs[]` / `video` / `audio` / `bgm` /
`base_image` / `overlays[].image`）统一为字符串，两种形式：

| 形式 | 说明 |
|---|---|
| `https://...` / `http://...` | 服务端流式下载（超时 `DOWNLOAD_TIMEOUT`，单文件上限 `MAX_INPUT_MB`） |
| `upload://<id>` | 先经 `POST /v1/uploads` 上传拿到的引用（适合无公网 URL 的文件） |

### job 模型（异步为主，可选同步）

重型操作都是 job：`POST /v1/jobs/<op>` 提交后立即返回，轮询 `GET /v1/jobs/{job_id}`
直到 `succeeded` / `failed`，再从 `result.files[].url` 下载产物。

三种等待方式，按需选：

1. **轮询**（推荐线上用）：`POST /v1/jobs/<op>` → 202 语义的 `{"status":"queued"}` → 轮询。
2. **同步阻塞**：加 `?sync=true&timeout=600`，请求挂住直到完成（超时未完则返回 202 + 当前状态，可继续轮询）。
3. **回调**：请求体带 `"callback_url": "http://你的服务/notify"`，job 结束后 POST 完整 job JSON 过去。

job JSON 结构：

```json
{
  "job_id": "1f0c9a2b3d4e5f60",
  "op": "concat",
  "status": "queued | running | succeeded | failed | cancelled",
  "progress": 0.42,
  "error": "",
  "result": {
    "files": [{
      "name": "concat.mp4",
      "url": "/v1/files/1f0c9a2b3d4e5f60/concat.mp4",
      "size_bytes": 1234567,
      "media": {"width":1080,"height":1920,"duration":21.5,"fps":30.0,
                 "vcodec":"h264","has_audio":true, "...":"..."}
    }]
  },
  "created_at": 1752700000.0, "started_at": null, "finished_at": null
}
```

- `progress`：0~1，长编码任务按已处理媒体时长估算。
- 产物按 `RETENTION_SECONDS`（默认 6 小时）过期清理，**业务侧拿到结果请及时下载转存自己的对象存储**。
- HTTP 状态码：同步模式下成功 200 / 失败 500 / 取消 499 / 超时未完 202；参数非法 422；缺鉴权 401。

## 接口一览

| 接口 | 类型 | 作用 | 替代主项目 video_pipeline.py 中的函数 |
|---|---|---|---|
| `GET /healthz` | 同步 | 存活 | — |
| `GET /v1/capabilities` | 同步 | 编码器/GPU/并发信息 | — |
| `POST /v1/uploads` | 同步 | 上传文件换 `upload://` 引用 | — |
| `POST /v1/probe` | 同步 | 探测宽高/时长/帧率/编码/旋转/音轨 | `_probe_av` `_get_video_duration` `_video_resolution_of_file` `_ff_probe_fps` `_ff_has_audio` `probe_video_meta` |
| `POST /v1/frame` | 同步 | 抽帧（支持 `-sseof` 抽真末帧），直接返回图片 | `_extract_frame_at_time` |
| `POST /v1/jobs/normalize` | job | 片段归一化：缩放保比+补边、统一帧率/像素格式/音轨 | `_ff_normalize_clip` `_normalize_tail` |
| `POST /v1/jobs/concat` | job | N 段拼接：内置归一化，逐相邻段硬切/xfade 转场，一次编码输出；全硬切走 copy 零编码 | `_concat_videos_ff` `_concat_chain_ff` `_ff_concat_hardcut` `_ff_xfade` `_append_brand_logo`(拼接部分) |
| `POST /v1/jobs/freeze` | job | 定格视频：底图+配音+多层动态 overlay（x/y/enable 表达式） | `_generate_freeze_video_from_plan` |
| `POST /v1/jobs/overlay_video` | job | 在视频上叠加图层（可选全幅底图渐显、时间窗、动画表达式） | `_generate_overlays_over_video` `_overlay_group_on_video` `_overlay_arrow_final` |
| `POST /v1/jobs/mix_voiceover` | job | 配音从指定秒起混入（原声压低），视频流 copy | `_mix_end_voiceover` |
| `POST /v1/jobs/mix_bgm` | job | BGM 循环截断/调音量/淡入淡出混入，视频流 copy | `_mix_bgm` |
| `POST /v1/jobs/concat_audio` | job | 音频拼接（copy，失败自动回退重编码） | `_concat_audio_files` |
| `POST /v1/jobs/silence` | job | 生成定长静音音频 | `_make_silent_audio` |
| `GET /v1/jobs/{id}` | 同步 | 查询 job | — |
| `DELETE /v1/jobs/{id}` | 同步 | 取消运行中 job / 删除产物 | — |
| `GET /v1/files/{job_id}/{name}` | 同步 | 下载产物 | — |

> 主项目里 **不该搬** 的部分（黑帧检测 PIL、字幕检测/去字幕走火山多模态、TTS、
> 对象存储上传）仍留在业务侧；本服务只承接 ffmpeg 的重活。

## 各接口详情

以下 `curl` 示例统一省略 `-H 'X-API-Key: ...'`。

### POST /v1/uploads

`multipart/form-data`，字段名 `file`。

```bash
curl -F file=@video.mp4 http://<host>:9000/v1/uploads
# → {"upload_id":"9650a916...","ref":"upload://9650a916...","name":"video.mp4","size_bytes":123}
```

### POST /v1/probe

```json
{"input": "https://.../v.mp4"}
```

返回：`{"width":540,"height":960,"duration":3.0,"fps":30.0,"r_frame_rate":"30/1",
"vcodec":"h264","pix_fmt":"yuv420p","sar":"1:1","rotation":0,
"has_audio":true,"acodec":"aac","sample_rate":44100,"channels":2,"size_bytes":123456}`

### POST /v1/frame

```json
{"input": "https://.../v.mp4", "time": 0.1, "from_end": true, "format": "png"}
```

- `from_end=true`（默认）：`time` 表示**距片尾秒数**，用 `-sseof` 定位真末帧（与主项目 P2-8 行为一致）。
- `from_end=false`：`time` 为绝对秒。
- 响应体即图片字节（`image/png` 或 `image/jpeg`）。

### POST /v1/jobs/normalize

```json
{
  "input": "https://.../v.mp4",
  "width": 1080, "height": 1920,      // 省略则用源分辨率（自动取偶）
  "fps": "30",                        // 省略则保源帧率（上限60），支持 "30000/1001"
  "quality": 18,                      // x264 CRF / NVENC CQ，默认 18
  "preset": "veryfast",               // 仅 libx264 回退时生效
  "audio_bitrate": "192k",
  "fit": "contain"                    // contain(默认)=保比缩放+黑边居中；cover=保比放大+居中裁切铺满(无黑边)
}
```

- `fit=contain`（默认，向后兼容）：`scale=保比缩放(decrease) + pad 黑边居中`，源比例与目标不符时留黑边。
- `fit=cover`：`scale=保比放大(increase) + crop 居中裁切铺满`，无黑边，与主项目 `_ff_normalize_clip`
  的实际行为一致（广告片管线全程无黑边的前提）——需要无黑边输出时传此值。
- 两种 fit 之外统一：`setsar=1 + fps + yuv420p`，音频统一 AAC 44.1k 立体声，无音轨自动铺静音，输出 `+faststart`。
- 尾帧规格化（`_normalize_tail`）即 `width/height=目标, fps="30"` 的本接口。

### POST /v1/jobs/concat

```json
{
  "inputs": ["https://.../user.mp4", "https://.../freeze.mp4", "https://.../tail.mp4"],
  "transitions": ["fade", null],       // 长度 = 段数-1；null=硬切
  "transition_duration": 0.5,
  "width": null, "height": null,       // 统一规格，默认取第一段
  "fps": null,                         // 默认取第一段实际帧率（保 60fps 不砍）
  "quality": 18,
  "normalize": true,                   // false=各段已同规格（省每段一遍编码）
  "fit": "contain"                     // normalize=true 时各段的归一方式，同 /v1/jobs/normalize 的 fit
}
```

- 可用转场：`fade` `slideleft` `slideright` `slideup` `slidedown` `circleopen`
  `circleclose` `dissolve` `wipeleft` `wiperight` `smoothleft` `smoothright`
  `fadeblack` `fadewhite`（覆盖主项目 TRANSITION_OPTIONS 全部本地转场）。
- 全部硬切时走 concat 解复用器 **copy 拼接（零编码）**；含转场时 N 段一次性
  filter_complex 链式输出，**只编码一遍**（对应主项目 `_concat_chain_ff` 的代际优化）。
- 输出总时长 ≈ Σ段长 − 转场数 × transition_duration。

### POST /v1/jobs/freeze

定格段合成：静态底图循环成视频 + 配音 + 多层带动画/时间窗的 overlay。

```json
{
  "base_image": "upload://<拍平底图>",
  "duration": 6.8,
  "audio": "https://.../merged_tts.mp3",   // 省略则自动铺等长静音
  "fps": 30,
  "overlays": [
    {"image": "upload://<字幕1.png>", "x": "(W-w)/2", "y": "H-h-120",
     "enable": "between(t,0,2.3)"},
    {"image": "upload://<箭头.png>", "x": "100+20*sin(2*PI*t)", "y": "300",
     "enable": "gte(t,1.0)", "prefilter": "format=rgba"}
  ]
}
```

- overlay 的 `x`/`y` 是 ffmpeg 像素表达式：可用 `t`（秒）、`W/H`（底视频宽高）、
  `w/h`（当前贴图宽高）、`min/max/sin/if` 等 —— 与主项目 layer_render 产出的
  `x_expr/y_expr/enable_expr/prefilter` 一一对应，直接透传即可。
- 表达式做了白名单校验（禁引号/分号/方括号），非法返回 422。
- x264 回退时自动加 `-tune stillimage`（与原管线一致）。

### POST /v1/jobs/overlay_video

```json
{
  "video": "https://.../final.mp4",
  "base_image": "upload://<全幅底图.png>",   // 可选：黑屏渐显场景
  "base_enable": "gte(t,12.5)",             // 底图出现时刻
  "overlays": [
    {"image": "upload://<搜索框组.png>", "x": "(W-w)/2", "y": "H*0.62",
     "enable": "between(t,3.0,15.2)"}
  ],
  "fps": 30,          // 可选：先把主视频重采样
  "quality": 18,
  "audio": "copy"     // copy=保原音轨；aac=重编码 192k
}
```

覆盖主项目三个场景：黑屏渐显（`base_image`+`base_enable`）、跨段搜索框组
（`enable=between(...)` 时间窗）、成片箭头叠加（动画表达式）。

### POST /v1/jobs/mix_voiceover

```json
{"video": "https://.../v.mp4", "audio": "https://.../tts.mp3",
 "start": 12.3, "voice_volume": 1.6, "bg_volume": 0.6}
```

视频流 `copy` 不重编码；源无音轨时自动只放配音。

### POST /v1/jobs/mix_bgm

```json
{"video": "https://.../v.mp4", "bgm": "https://.../bgm.mp3",
 "volume": 0.6, "fade_in": 1.0, "fade_out": 2.0, "keep_voice": true}
```

BGM 自动循环补齐、截到视频时长；`keep_voice=false` 直接替换原音轨。视频流 `copy`。

### POST /v1/jobs/concat_audio

```json
{"inputs": ["https://.../a.mp3", "https://.../b.mp3"], "format": "mp3"}
```

### POST /v1/jobs/silence

```json
{"duration": 6.8, "format": "mp3"}
```

### GET /v1/jobs/{job_id} · DELETE /v1/jobs/{job_id} · GET /v1/files/{job_id}/{name}

查询 / 取消（运行中）或删除（已结束）/ 下载产物。产物默认保留 6 小时。

## 部署

GPU 服务器前置条件：NVIDIA 驱动 + Docker + [nvidia-container-toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
（`nvidia-smi` 与 `docker run --rm --gpus all ubuntu nvidia-smi` 都能跑通即可）。

```bash
cd gpu-ffmpeg-service
docker build -t gpu-ffmpeg-service .
#（国内）docker build --build-arg APT_MIRROR=http://mirrors.aliyun.com \
#         --build-arg PIP_INDEX=https://mirrors.aliyun.com/pypi/simple -t gpu-ffmpeg-service .

docker run -d --name gpu-ffmpeg --restart unless-stopped \
  --gpus all -p 9000:9000 \
  -e API_KEY=换成你的密钥 \
  -e MAX_CONCURRENT_JOBS=4 \
  -v /data/gpu-ffmpeg:/data \
  gpu-ffmpeg-service
```

或 `docker compose up -d --build`（见 docker-compose.yml）。

**验证 GPU 生效**：`curl -H 'X-API-Key: ...' http://127.0.0.1:9000/v1/capabilities`
返回 `"video_encoder": "h264_nvenc"` 且 `gpu.available=true`。若为 `libx264`，
说明容器没拿到 GPU（检查 `--gpus all` 与 nvidia-container-toolkit），服务仍可用但走 CPU。

镜像基于 `ubuntu:22.04`（无需 CUDA 基础镜像）：NVENC 只依赖宿主驱动库，由
nvidia-container-toolkit 按镜像内 `NVIDIA_DRIVER_CAPABILITIES=compute,video,utility`
在运行时注入。

### 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `API_KEY` | 自动生成并写入 `<DATA_DIR>/.api_key` | 显式设置后覆盖自动生成的 key（生产推荐） |
| `VIDEO_ENCODER` | `auto` | `auto`/`h264_nvenc`/`hevc_nvenc`/`libx264` |
| `NVENC_PRESET` | `p5` | NVENC 预设 p1(快)~p7(好) |
| `HWACCEL` | `auto` | `auto`=NVENC 可用时对视频输入启用 NVDEC 解码；`off` 关闭 |
| `MAX_CONCURRENT_JOBS` | `4` | 并发 job 数（也是 NVENC 并发会话数上限口径） |
| `X264_THREADS` | 0（自动） | libx264 回退时每路线程数，0=核数÷并发 |
| `MAX_INPUT_MB` | `2048` | 单输入文件大小上限 |
| `DOWNLOAD_TIMEOUT` | `300` | 拉取输入 URL 超时（秒） |
| `RETENTION_SECONDS` | `21600` | 产物/上传保留时长 |
| `PUBLIC_BASE_URL` | 空 | 设置后结果文件额外给 `absolute_url` |
| `FFMPEG_TIMEOUT_SCALE` | `1.0` | 所有 ffmpeg 超时的缩放系数 |

## 业务侧接入示例

```python
import time
import requests

BASE = "http://gpu-server:9000"
HEADERS = {"X-API-Key": "你的密钥"}


def run_job(op: str, payload: dict, timeout: float = 900) -> dict:
    """提交 job 并等待完成，返回 result；失败抛异常。"""
    r = requests.post(f"{BASE}/v1/jobs/{op}", json=payload, headers=HEADERS, timeout=30)
    r.raise_for_status()
    job = r.json()
    deadline = time.time() + timeout
    while job["status"] in ("queued", "running"):
        if time.time() > deadline:
            requests.delete(f"{BASE}/v1/jobs/{job['job_id']}", headers=HEADERS)
            raise TimeoutError(f"gpu-ffmpeg job 超时: {op}")
        time.sleep(2)
        job = requests.get(f"{BASE}/v1/jobs/{job['job_id']}",
                           headers=HEADERS, timeout=30).json()
    if job["status"] != "succeeded":
        raise RuntimeError(f"gpu-ffmpeg {op} 失败: {job['error']}")
    return job["result"]


def download(file_entry: dict, local_path: str):
    with requests.get(f"{BASE}{file_entry['url']}", headers=HEADERS,
                      stream=True, timeout=300) as resp:
        resp.raise_for_status()
        with open(local_path, "wb") as f:
            for chunk in resp.iter_content(1 << 16):
                f.write(chunk)


# 例：用户视频 + 定格段 + 尾帧，第一处转场 fade，第二处硬切
result = run_job("concat", {
    "inputs": [user_video_url, freeze_url, tail_url],
    "transitions": ["fade", None],
})
download(result["files"][0], "/tmp/final.mp4")
# 之后照旧走业务自己的 _upload_video_to_s3 转存
```

对应主项目的改造建议（在 `src/tools/video_pipeline.py` 内做适配层）：

| 原调用 | 改为 |
|---|---|
| `_ff_normalize_clip(src, dst, w, h, fps)` | `run_job("normalize", {...})` + 下载 |
| `_concat_chain_ff(urls, transitions, ...)` | `run_job("concat", {"inputs": urls, "transitions": transitions})`（成片 URL 直接传给服务，省一次本地下载） |
| `_generate_freeze_video_from_plan(plan, audio, dur, ...)` | plan 的 base/overlays 上传后 `run_job("freeze", ...)`（`spec.x_expr→x` 等原样透传） |
| `_generate_overlays_over_video` / `_overlay_group_on_video` / `_overlay_arrow_final` | `run_job("overlay_video", ...)` |
| `_mix_end_voiceover` / `_mix_bgm` | `run_job("mix_voiceover"/"mix_bgm", ...)` |
| `_HEAVY_FFMPEG_SEMAPHORE` 门控 | 删除——并发限制由本服务 `MAX_CONCURRENT_JOBS` 统一承担 |

## 运维与调优

- **并发**：NVENC 编码几乎不占 CPU。消费级卡（GeForce）驱动限并发编码会话
  （新驱动一般 5~8 路），`MAX_CONCURRENT_JOBS` 别超过这个数；数据中心卡（T4/A10/L4）无此限制可调高。
- **画质**：NVENC `-cq` 与 x264 `-crf` 用同一 `quality` 值（默认 18），p5+hq+spatial/temporal-aq
  下观感与 x264 veryfast/CRF18 相当，码率略高。要更小体积可 `quality: 21` 或 `NVENC_PRESET=p6`。
- **磁盘**：`/data` 卷存输入/产物，按吞吐给足空间；过期自动清理（`RETENTION_SECONDS`）。
- **监控**：`/healthz` 探活；`/v1/capabilities` 看编码器实际状态；`nvidia-smi dmon -s u`
  看 NVENC 利用率（`enc` 列）。
- **日志**：`docker logs gpu-ffmpeg`，每个 job 的失败原因也在 job JSON 的 `error` 里。
