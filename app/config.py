"""集中读环境变量配置。全部有安全默认值，零配置即可起服务。"""

import logging
import os
import secrets

logger = logging.getLogger("gpu-ffmpeg.config")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


# 数据根目录：jobs/<job_id>/、uploads/<upload_id>/ 都在其下
DATA_DIR = os.getenv("DATA_DIR", "/data")


def _resolve_api_key(data_dir: str):
    """返回 (api_key, source)。source ∈ {env, file, generated, ephemeral}。

    优先级：env API_KEY > <DATA_DIR>/.api_key 文件 > 首次生成并写入文件。
    数据目录不可写时退化为内存里的临时随机 key（重启会变）。
    这样零配置起服务也强制鉴权，避免忘设 env 导致裸奔。
    """
    env_key = (os.getenv("API_KEY") or "").strip()
    if env_key:
        return env_key, "env"

    key_file = os.path.join(data_dir, ".api_key")

    try:
        with open(key_file, "r", encoding="utf-8") as f:
            k = f.read().strip()
        if k:
            return k, "file"
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning("读取 %s 失败：%s；将重新生成", key_file, e)

    new_key = secrets.token_urlsafe(32)
    try:
        os.makedirs(data_dir, exist_ok=True)
        # O_CREAT|O_EXCL 原子创建，防多进程并发双写
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new_key)
        return new_key, "generated"
    except FileExistsError:
        # 并发下别的进程刚写完，重读
        try:
            with open(key_file, "r", encoding="utf-8") as f:
                k = f.read().strip()
            if k:
                return k, "file"
        except OSError:
            pass
        return new_key, "ephemeral"
    except OSError as e:
        # 数据目录不可写（只读挂载/权限问题）——内存临时 key，重启会变
        logger.warning("无法写入 %s：%s；本次用临时随机 key（重启会变）", key_file, e)
        return new_key, "ephemeral"


# 鉴权：除 /healthz 外所有 /v1/* 请求必须带 X-API-Key 头。
# env 未设时自动生成一把随机 key 写入 <DATA_DIR>/.api_key，重启复用（见 _resolve_api_key）。
API_KEY, API_KEY_SOURCE = _resolve_api_key(DATA_DIR)

# 视频编码器：auto（默认，探测 NVENC 失败自动退 libx264）| h264_nvenc | hevc_nvenc | libx264
VIDEO_ENCODER = (os.getenv("VIDEO_ENCODER") or "auto").strip().lower()

# NVENC 预设 p1(最快)~p7(最好)；默认 p5 与 x264 veryfast/CRF18 的画质档大致对齐
NVENC_PRESET = (os.getenv("NVENC_PRESET") or "p5").strip()

# GPU 解码（NVDEC）：auto（NVENC 可用时对视频输入加 -hwaccel cuda，失败 ffmpeg 自动回软解）| off
HWACCEL = (os.getenv("HWACCEL") or "auto").strip().lower()

# 同时运行的重型 job 数。NVENC 下编码不占 CPU，可比纯 CPU 模式调高。
MAX_CONCURRENT_JOBS = _int("MAX_CONCURRENT_JOBS", 4)

# libx264 回退时每路编码线程数（0=按核数/并发自动算，与原管线口径一致）
X264_THREADS = _int("X264_THREADS", 0)

# 输入下载限制
DOWNLOAD_TIMEOUT = _int("DOWNLOAD_TIMEOUT", 300)          # 秒
MAX_INPUT_MB = _int("MAX_INPUT_MB", 2048)                 # 单个输入文件上限

# job/upload 产物保留时长（秒），后台线程定期清理
RETENTION_SECONDS = _int("RETENTION_SECONDS", 6 * 3600)

# 生成绝对下载 URL 用（不设则结果里只给相对路径）
PUBLIC_BASE_URL = (os.getenv("PUBLIC_BASE_URL") or "").rstrip("/")

# ffmpeg 超时整体缩放系数（机器慢可调大）
TIMEOUT_SCALE = _float("FFMPEG_TIMEOUT_SCALE", 1.0)
