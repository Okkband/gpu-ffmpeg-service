"""GPU FFmpeg 转码服务 —— HTTP 入口。

把主项目（造梦次元广告尾帧工作台）里所有高 CPU 负载的 ffmpeg 操作搬到
带 NVIDIA GPU 的机器上，通过 HTTP 接口供线上业务调用。
接口全貌见 API.md；交互式文档起服务后开 /docs（Swagger UI）。
"""

import logging
import os
import shutil
import tempfile
import uuid

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response

from . import config, ops
from .ffmpeg_utils import (FFMPEG, FfmpegError, active_encoder, gpu_info,
                           probe_media, run_ffmpeg)
from .jobs import JOBS_DIR, UPLOADS_DIR, manager
from .models import (ConcatAudioRequest, ConcatRequest, FrameRequest,
                     FreezeRequest, MixBgmRequest, MixVoiceoverRequest,
                     NormalizeRequest, OverlayVideoRequest, ProbeRequest,
                     SilenceRequest)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("gpu-ffmpeg")

app = FastAPI(
    title="GPU FFmpeg Service",
    version="1.0.0",
    description="造梦次元广告尾帧管线的 FFmpeg GPU 转码卸载服务。详见 API.md。",
)


# ------------------------------------------------------------------ 鉴权
async def require_api_key(request: Request):
    if not config.API_KEY:
        return
    if request.headers.get("X-API-Key", "") != config.API_KEY:
        raise HTTPException(status_code=401, detail="X-API-Key 缺失或错误")


# ------------------------------------------------------------------ 健康/能力
@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/v1/capabilities", dependencies=[Depends(require_api_key)])
def capabilities():
    return {
        "video_encoder": active_encoder(),
        "gpu": gpu_info(),
        "hwaccel_decode": bool(config.HWACCEL != "off" and active_encoder() != "libx264"),
        "max_concurrent_jobs": config.MAX_CONCURRENT_JOBS,
        "retention_seconds": config.RETENTION_SECONDS,
    }


# ------------------------------------------------------------------ 上传
@app.post("/v1/uploads", dependencies=[Depends(require_api_key)])
async def create_upload(file: UploadFile = File(...)):
    """上传一个媒体文件，返回可在各 job 输入里引用的 upload://<id>。"""
    uid = uuid.uuid4().hex[:16]
    updir = os.path.join(UPLOADS_DIR, uid)
    os.makedirs(updir, exist_ok=True)
    safe_name = os.path.basename(file.filename or "file.bin") or "file.bin"
    dest = os.path.join(updir, safe_name)
    size = 0
    limit = config.MAX_INPUT_MB * 1024 * 1024
    with open(dest, "wb") as f:
        while True:
            chunk = await file.read(1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                f.close()
                shutil.rmtree(updir, ignore_errors=True)
                raise HTTPException(413, f"文件超过上限 {config.MAX_INPUT_MB}MB")
            f.write(chunk)
    return {"upload_id": uid, "ref": f"upload://{uid}", "name": safe_name, "size_bytes": size}


# ------------------------------------------------------------------ 同步轻操作
@app.post("/v1/probe", dependencies=[Depends(require_api_key)])
def probe(req: ProbeRequest):
    """探测媒体参数（宽高/时长/帧率/编码/旋转/音轨）。轻操作，同步返回。"""
    tmp = tempfile.mkdtemp(prefix="probe_", dir=config.DATA_DIR)
    try:
        # 远程 URL 且是 faststart MP4 时 ffprobe 可直读；统一先落地，行为可预期
        path = ops.resolve_input(req.input, tmp, "probe.bin")
        return probe_media(path)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(400, str(e))
    except FfmpegError as e:
        raise HTTPException(422, str(e))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@app.post("/v1/frame", dependencies=[Depends(require_api_key)])
def extract_frame(req: FrameRequest):
    """抽一帧，直接返回图片字节（对应主项目 _extract_frame_at_time，含 -sseof 抽真末帧）。"""
    tmp = tempfile.mkdtemp(prefix="frame_", dir=config.DATA_DIR)
    try:
        path = ops.resolve_input(req.input, tmp, "src.mp4")
        out = os.path.join(tmp, f"frame.{req.format}")
        seek = ["-sseof", f"-{req.time}"] if req.from_end else ["-ss", str(req.time)]
        cmd = [FFMPEG, "-y", *seek, "-i", path, "-vframes", "1", "-q:v", "2", out]
        run_ffmpeg(cmd, 120, expect_output=out)
        media_type = "image/png" if req.format == "png" else "image/jpeg"
        with open(out, "rb") as f:
            return Response(content=f.read(), media_type=media_type)
    except (ValueError, FileNotFoundError) as e:
        raise HTTPException(400, str(e))
    except FfmpegError as e:
        raise HTTPException(422, str(e))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ 异步 job
_OPS = {
    "normalize": (NormalizeRequest, ops.op_normalize),
    "concat": (ConcatRequest, ops.op_concat),
    "freeze": (FreezeRequest, ops.op_freeze),
    "overlay_video": (OverlayVideoRequest, ops.op_overlay_video),
    "mix_voiceover": (MixVoiceoverRequest, ops.op_mix_voiceover),
    "mix_bgm": (MixBgmRequest, ops.op_mix_bgm),
    "concat_audio": (ConcatAudioRequest, ops.op_concat_audio),
    "silence": (SilenceRequest, ops.op_silence),
}


def _submit(op: str, params, sync: bool, timeout: float):
    _, handler = _OPS[op]
    job = manager.submit(op, params.model_dump(), lambda j: handler(j, params),
                         callback_url=params.callback_url or "")
    if sync:
        manager.wait(job, timeout)
        if job.status in ("queued", "running"):
            return JSONResponse(status_code=202, content=job.to_dict())
    code = {"failed": 500, "cancelled": 499}.get(job.status, 200)
    return JSONResponse(status_code=code, content=job.to_dict())


def _make_job_endpoint(op_name: str, model_cls):
    async def endpoint(
        params: model_cls,  # type: ignore[valid-type]
        sync: bool = Query(False, description="true=阻塞等待完成（配合 timeout）"),
        timeout: float = Query(600, ge=1, le=3600, description="sync 等待秒数，超时返回 202"),
    ):
        return _submit(op_name, params, sync, timeout)
    endpoint.__name__ = f"job_{op_name}"
    return endpoint


for _name, (_model, _) in _OPS.items():
    app.post(f"/v1/jobs/{_name}", dependencies=[Depends(require_api_key)],
             name=f"创建 {_name} 任务")(_make_job_endpoint(_name, _model))


@app.get("/v1/jobs/{job_id}", dependencies=[Depends(require_api_key)])
def get_job(job_id: str):
    job = manager.get(job_id)
    if not job:
        raise HTTPException(404, "job 不存在或已被清理")
    return job.to_dict()


@app.delete("/v1/jobs/{job_id}", dependencies=[Depends(require_api_key)])
def delete_job(job_id: str):
    """运行中→取消；已结束→删除产物目录。"""
    if not manager.cancel_or_delete(job_id):
        raise HTTPException(404, "job 不存在")
    return {"ok": True}


# ------------------------------------------------------------------ 产物下载
@app.get("/v1/files/{job_id}/{name}", dependencies=[Depends(require_api_key)])
def download(job_id: str, name: str):
    if "/" in name or ".." in name or ".." in job_id or "/" in job_id:
        raise HTTPException(400, "非法路径")
    path = os.path.join(JOBS_DIR, job_id, "out", name)
    if not os.path.isfile(path):
        raise HTTPException(404, "文件不存在或已过期清理")
    media_type = "video/mp4" if name.endswith(".mp4") else "application/octet-stream"
    return FileResponse(path, media_type=media_type, filename=name)


@app.on_event("startup")
def _startup():
    logger.info("[startup] encoder=%s gpu=%s data_dir=%s workers=%s",
                active_encoder(), gpu_info(), config.DATA_DIR, config.MAX_CONCURRENT_JOBS)
    src = config.API_KEY_SOURCE
    if src == "env":
        logger.info("[startup] api_key=env（来自 API_KEY 环境变量）")
    elif src == "file":
        logger.info("[startup] api_key=file（读取 %s/.api_key）", config.DATA_DIR)
    elif src == "generated":
        logger.warning(
            "[startup] 未设置 API_KEY env，已生成随机 key 并写入 %s/.api_key。"
            "调用方请带上： X-API-Key: %s",
            config.DATA_DIR, config.API_KEY)
    else:  # ephemeral
        logger.warning(
            "[startup] API_KEY env 未设且 %s/.api_key 不可写，本次使用临时随机 key（重启会变）。"
            "调用方请带上： X-API-Key: %s",
            config.DATA_DIR, config.API_KEY)
