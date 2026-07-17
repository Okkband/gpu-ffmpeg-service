"""ffmpeg/ffprobe 执行与探测工具。

移植自主项目 src/tools/video_pipeline.py 的探测/执行逻辑，并新增：
- NVENC 自动检测：启动时试编码一帧，成功用 h264_nvenc，失败回退 libx264（纯 CPU 环境同样可跑）；
- encode_args()：编码参数单一事实源，NVENC 的 -cq 与 x264 的 -crf 用同一 quality 数值；
- run_ffmpeg()：Popen + -progress 管道，支持超时杀进程、进度回调、外部取消。
"""

import json
import logging
import os
import shutil
import subprocess
import threading
from typing import Callable, Optional, Tuple

from . import config

logger = logging.getLogger(__name__)

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"


class FfmpegError(RuntimeError):
    pass


class JobCancelled(RuntimeError):
    pass


# ------------------------------------------------------------------
# 编码器检测
# ------------------------------------------------------------------
_ENCODER_LOCK = threading.Lock()
_ACTIVE_ENCODER: Optional[str] = None       # 检测后缓存："h264_nvenc" / "hevc_nvenc" / "libx264"


def _try_encoder(name: str) -> bool:
    """用 lavfi 黑帧试编码一次，验证编码器在当前环境真正可用（NVENC 需要宿主 GPU 驱动注入）。"""
    cmd = [FFMPEG, "-hide_banner", "-v", "error",
           "-f", "lavfi", "-i", "color=black:s=256x256:d=0.2",
           "-frames:v", "3", "-c:v", name, "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        ok = r.returncode == 0
        if not ok:
            logger.info("encoder %s not usable: %s", name, (r.stderr or "")[-300:])
        return ok
    except Exception as e:
        logger.info("encoder %s probe failed: %s", name, e)
        return False


def active_encoder() -> str:
    """返回本进程实际使用的视频编码器（首次调用探测并缓存）。"""
    global _ACTIVE_ENCODER
    if _ACTIVE_ENCODER:
        return _ACTIVE_ENCODER
    with _ENCODER_LOCK:
        if _ACTIVE_ENCODER:
            return _ACTIVE_ENCODER
        pref = config.VIDEO_ENCODER
        if pref in ("h264_nvenc", "hevc_nvenc", "libx264"):
            candidates = [pref]
        else:  # auto
            candidates = ["h264_nvenc"]
        chosen = "libx264"
        for c in candidates:
            if c == "libx264" or _try_encoder(c):
                chosen = c
                break
        if chosen != "libx264" and chosen not in ("h264_nvenc", "hevc_nvenc"):
            chosen = "libx264"
        _ACTIVE_ENCODER = chosen
        logger.info("[init] video encoder = %s (pref=%s)", chosen, pref)
        return chosen


def gpu_info() -> dict:
    """nvidia-smi 摘要（无 GPU 环境返回 available=False）。"""
    smi = shutil.which("nvidia-smi")
    if not smi:
        return {"available": False}
    try:
        r = subprocess.run([smi, "--query-gpu=name,memory.total,utilization.gpu",
                            "--format=csv,noheader"], capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return {"available": False, "error": (r.stderr or "").strip()[:200]}
        gpus = [line.strip() for line in r.stdout.splitlines() if line.strip()]
        return {"available": bool(gpus), "gpus": gpus}
    except Exception as e:
        return {"available": False, "error": str(e)[:200]}


def _x264_threads() -> str:
    if config.X264_THREADS > 0:
        return str(config.X264_THREADS)
    try:
        ncpu = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        ncpu = os.cpu_count() or 4
    return str(max(1, ncpu // max(1, config.MAX_CONCURRENT_JOBS)))


def encode_args(quality: int = 18, preset: str = "veryfast", tune: str = None,
                pix_fmt: str = "yuv420p") -> list:
    """视频编码参数单一事实源（对应原管线 _x264_encode_args）。
    quality：libx264 的 -crf / NVENC 的 -cq 共用（NVENC 同数值下体积略大、画质相当）。
    tune 仅 x264 生效（如 stillimage），NVENC 固定 -tune hq。"""
    enc = active_encoder()
    if enc in ("h264_nvenc", "hevc_nvenc"):
        args = ["-c:v", enc, "-preset", config.NVENC_PRESET, "-tune", "hq",
                "-rc", "vbr", "-cq", str(quality), "-b:v", "0",
                "-spatial-aq", "1", "-temporal-aq", "1"]
    else:
        args = ["-c:v", "libx264", "-preset", str(preset), "-crf", str(quality),
                "-threads", _x264_threads()]
        if tune:
            args += ["-tune", str(tune)]
    if pix_fmt:
        args += ["-pix_fmt", str(pix_fmt)]
    return args


def hwaccel_input_args() -> list:
    """视频输入的 GPU 解码前缀参数（放在对应 -i 之前）。不锁 -hwaccel_output_format，
    解码帧回系统内存，与 CPU 滤镜（overlay/xfade/scale）自由组合；hwaccel 初始化失败
    ffmpeg 自动回退软解，不会失败。仅在 NVENC 可用且 HWACCEL!=off 时启用。"""
    if config.HWACCEL == "off":
        return []
    if active_encoder() in ("h264_nvenc", "hevc_nvenc"):
        return ["-hwaccel", "cuda"]
    return []


# ------------------------------------------------------------------
# 执行
# ------------------------------------------------------------------

def run_ffmpeg(cmd: list, timeout: float,
               progress_cb: Optional[Callable[[float], None]] = None,
               cancel_event: Optional[threading.Event] = None,
               expect_output: str = "") -> None:
    """执行 ffmpeg，失败/超时/被取消抛异常。
    progress_cb(秒)：解析 -progress 管道的 out_time，回调已处理到的媒体时间。
    cancel_event 置位 → 杀进程并抛 JobCancelled。"""
    import time as _time
    timeout = timeout * config.TIMEOUT_SCALE
    full = [cmd[0], "-nostdin", "-hide_banner", "-nostats",
            "-progress", "pipe:1"] + cmd[1:]
    proc = subprocess.Popen(full, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    stderr_chunks = []
    killed_reason = {}                        # watchdog → 主线程传杀因

    def _read_stderr():
        for line in proc.stderr:
            stderr_chunks.append(line)
            if len(stderr_chunks) > 400:      # 只留尾部，防长任务日志占内存
                del stderr_chunks[:200]

    def _watchdog():
        """独立于 stdout 读取的看门狗：即使 ffmpeg 完全卡死不吐 progress，
        超时/取消也能强杀进程，绝不让 worker 线程被 readline 永久挂住。"""
        deadline = _time.monotonic() + timeout
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                killed_reason["why"] = "cancelled"
                proc.kill()
                return
            if _time.monotonic() > deadline:
                killed_reason["why"] = "timeout"
                proc.kill()
                return
            _time.sleep(0.5)

    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_dog = threading.Thread(target=_watchdog, daemon=True)
    t_err.start()
    t_dog.start()
    try:
        for line in proc.stdout:
            line = line.strip()
            if progress_cb and (line.startswith("out_time_ms=") or line.startswith("out_time_us=")):
                try:
                    progress_cb(int(line.split("=", 1)[1]) / 1_000_000.0)
                except ValueError:
                    pass
        proc.wait(timeout=30)
    finally:
        try:
            proc.kill()
        except Exception:
            pass
        t_dog.join(timeout=5)
        t_err.join(timeout=5)

    if killed_reason.get("why") == "cancelled":
        raise JobCancelled("job cancelled")
    if killed_reason.get("why") == "timeout":
        raise FfmpegError(f"ffmpeg 超时（>{int(timeout)}s），进程已强杀")
    if proc.returncode != 0:
        tail = "".join(stderr_chunks)[-800:]
        raise FfmpegError(f"ffmpeg 失败(rc={proc.returncode}): {tail}")
    if expect_output and not os.path.exists(expect_output):
        raise FfmpegError("ffmpeg 执行完成但输出文件不存在")


def run_ffprobe(args: list, timeout: float = 30) -> str:
    r = subprocess.run([FFPROBE, "-v", "error"] + args,
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise FfmpegError(f"ffprobe 失败: {(r.stderr or '')[-400:]}")
    return r.stdout


# ------------------------------------------------------------------
# 探测（对应原管线 _probe_av / _get_video_duration / _ff_probe_fps 等）
# ------------------------------------------------------------------

def probe_media(path: str) -> dict:
    """一次 ffprobe 取全量关键参数。字段与主项目 _probe_av 对齐并补 duration/fps 浮点值。"""
    out = run_ffprobe(["-show_streams", "-show_format", "-of", "json", path], 60)
    data = json.loads(out or "{}")
    info = {"vcodec": "", "width": 0, "height": 0, "pix_fmt": "", "sar": "",
            "r_frame_rate": "", "avg_frame_rate": "", "fps": 0.0, "rotation": 0,
            "duration": 0.0, "has_audio": False, "acodec": "", "sample_rate": 0,
            "channels": 0, "size_bytes": 0}
    fmt = data.get("format") or {}
    try:
        info["duration"] = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        pass
    try:
        info["size_bytes"] = int(fmt.get("size") or 0)
    except (TypeError, ValueError):
        pass
    for s in data.get("streams", []):
        ct = s.get("codec_type")
        if ct == "video" and not info["vcodec"]:
            info["vcodec"] = s.get("codec_name", "") or ""
            info["width"] = int(s.get("width", 0) or 0)
            info["height"] = int(s.get("height", 0) or 0)
            info["pix_fmt"] = s.get("pix_fmt", "") or ""
            info["sar"] = s.get("sample_aspect_ratio", "") or ""
            info["r_frame_rate"] = s.get("r_frame_rate", "") or ""
            info["avg_frame_rate"] = s.get("avg_frame_rate", "") or ""
            info["fps"] = fps_to_float(info["r_frame_rate"])
            rot = 0
            for sd in (s.get("side_data_list") or []):
                if "rotation" in sd:
                    try:
                        rot = int(round(float(sd.get("rotation") or 0)))
                    except (TypeError, ValueError):
                        rot = 0
            try:
                if not rot and (s.get("tags") or {}).get("rotate"):
                    rot = int(round(float(s["tags"]["rotate"])))
            except (TypeError, ValueError):
                pass
            info["rotation"] = rot % 360
        elif ct == "audio" and not info["has_audio"]:
            info["has_audio"] = True
            info["acodec"] = s.get("codec_name", "") or ""
            info["sample_rate"] = int(s.get("sample_rate", 0) or 0)
            info["channels"] = int(s.get("channels", 0) or 0)
    return info


def fps_to_float(s) -> float:
    try:
        s = str(s).strip()
        if "/" in s:
            n, d = s.split("/")[:2]
            return float(n) / float(d) if float(d) else 0.0
        return float(s) if s else 0.0
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def video_duration(path: str) -> float:
    out = run_ffprobe(["-show_entries", "format=duration",
                       "-of", "default=noprint_wrappers=1:nokey=1", path])
    return float(out.strip())


def video_resolution(path: str) -> Tuple[int, int]:
    out = run_ffprobe(["-select_streams", "v:0", "-show_entries", "stream=width,height",
                       "-of", "csv=p=0", path])
    w, h = out.strip().split(",")
    return int(w), int(h)


def has_audio(path: str) -> bool:
    out = run_ffprobe(["-select_streams", "a:0", "-show_entries", "stream=index",
                       "-of", "csv=p=0", path])
    return bool(out.strip())


def probe_fps_str(path: str, cap: float = 60.0) -> str:
    """探源帧率（'60/1'/'30000/1001' 原样分数），上限 cap，失败回 '30'。与原 _ff_probe_fps 一致。"""
    try:
        out = run_ffprobe(["-select_streams", "v:0", "-show_entries", "stream=r_frame_rate",
                           "-of", "default=nk=1:nw=1", path])
    except FfmpegError:
        return "30"
    lines = (out or "").strip().splitlines()
    raw = lines[0].strip() if lines else ""
    val = fps_to_float(raw or "30")
    if val <= 0:
        return "30"
    return str(int(cap)) if val > cap else raw
