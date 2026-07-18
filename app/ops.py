"""各操作实现——从主项目 src/tools/video_pipeline.py 逐一移植的 ffmpeg 命令构造，
编码段替换为 encode_args()（NVENC 优先、自动回退 libx264）。

每个 op_xxx(job, params) 返回 result dict：{"files": [{name,url,size_bytes,media:{...}}]}
"""

import logging
import os
import shutil
from typing import List, Optional

import requests

from . import config
from .ffmpeg_utils import (FFMPEG, FfmpegError, encode_args, has_audio,
                           hwaccel_input_args, probe_fps_str, probe_media,
                           run_ffmpeg, video_duration, video_resolution)
from .jobs import UPLOADS_DIR, Job

logger = logging.getLogger(__name__)

XFADE_DUR_DEFAULT = 0.5


# ------------------------------------------------------------------
# 输入解析 / 输出登记
# ------------------------------------------------------------------

def resolve_input(spec: str, workdir: str, name: str) -> str:
    """把输入描述解析为本地文件路径。upload://id → 上传区文件；http(s) → 流式下载。"""
    spec = (spec or "").strip()
    if spec.startswith("upload://"):
        uid = spec[len("upload://"):].strip("/")
        if "/" in uid or ".." in uid:
            raise ValueError(f"非法 upload id: {uid}")
        updir = os.path.join(UPLOADS_DIR, uid)
        if not os.path.isdir(updir):
            raise FileNotFoundError(f"upload 不存在或已过期: {uid}")
        files = os.listdir(updir)
        if not files:
            raise FileNotFoundError(f"upload 目录为空: {uid}")
        return os.path.join(updir, files[0])
    if spec.startswith("http://") or spec.startswith("https://"):
        local = os.path.join(workdir, f"in_{name}")
        limit = config.MAX_INPUT_MB * 1024 * 1024
        got = 0
        with requests.get(spec, stream=True, timeout=config.DOWNLOAD_TIMEOUT) as resp:
            resp.raise_for_status()
            with open(local, "wb") as f:
                for chunk in resp.iter_content(1 << 16):
                    if chunk:
                        got += len(chunk)
                        if got > limit:
                            raise ValueError(f"输入超过大小上限 {config.MAX_INPUT_MB}MB: {spec[:120]}")
                        f.write(chunk)
        return local
    raise ValueError(f"不支持的输入形式（须为 http(s) URL 或 upload://id）: {spec[:120]}")


def _register_output(job: Job, path: str, probe: bool = True) -> dict:
    name = os.path.basename(path)
    entry = {
        "name": name,
        "url": f"/v1/files/{job.job_id}/{name}",
        "size_bytes": os.path.getsize(path),
    }
    if config.PUBLIC_BASE_URL:
        entry["absolute_url"] = f"{config.PUBLIC_BASE_URL}{entry['url']}"
    if probe:
        try:
            entry["media"] = probe_media(path)
        except Exception as e:
            logger.warning("[job %s] 输出探测失败: %s", job.job_id, e)
    return entry


def _progress_cb(job: Job, total_seconds: float):
    if total_seconds <= 0:
        return None

    def cb(done: float):
        job.progress = min(0.99, done / total_seconds)
    return cb


# ------------------------------------------------------------------
# 归一化（对应 _ff_normalize_clip）
# ------------------------------------------------------------------

def _normalize_clip(job: Job, src: str, dst: str, w: int, h: int, fps: str,
                    quality: int, preset: str, audio_bitrate: str = "192k",
                    timeout: float = 1800, fit: str = "contain") -> None:
    if fit == "cover":
        vf = (f"scale={w}:{h}:force_original_aspect_ratio=increase,"
              f"crop={w}:{h},setsar=1,fps={fps},format=yuv420p")
    else:
        vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
              f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,fps={fps},format=yuv420p")
    enc = [*encode_args(quality=quality, preset=preset),
           "-c:a", "aac", "-b:a", audio_bitrate, "-ar", "44100", "-ac", "2",
           "-movflags", "+faststart"]
    hw = hwaccel_input_args()
    if has_audio(src):
        cmd = [FFMPEG, "-y", *hw, "-i", src, "-filter:v", vf,
               "-map", "0:v", "-map", "0:a"] + enc + [dst]
    else:
        cmd = [FFMPEG, "-y", *hw, "-i", src,
               "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
               "-filter:v", vf, "-map", "0:v", "-map", "1:a", "-shortest"] + enc + [dst]
    try:
        dur = video_duration(src)
    except Exception:
        dur = 0
    run_ffmpeg(cmd, timeout, progress_cb=_progress_cb(job, dur),
               cancel_event=job.cancel_event, expect_output=dst)


def _even(n: int) -> int:
    return n if n % 2 == 0 else n - 1


def op_normalize(job: Job, p) -> dict:
    src = resolve_input(p.input, job.dir, "0.mp4")
    sw, sh = video_resolution(src)
    w = _even(p.width or sw)
    h = _even(p.height or sh)
    fps = p.fps or probe_fps_str(src)
    dst = os.path.join(job.out_dir, "normalized.mp4")
    _normalize_clip(job, src, dst, w, h, fps, p.quality, p.preset, p.audio_bitrate, fit=p.fit)
    return {"files": [_register_output(job, dst)]}


# ------------------------------------------------------------------
# 拼接（对应 _concat_chain_ff / _ff_concat_hardcut / _ff_xfade）
# ------------------------------------------------------------------

def op_concat(job: Job, p) -> dict:
    n = len(p.inputs)
    transitions: List[Optional[str]] = list(p.transitions or [])
    if len(transitions) < n - 1:
        transitions += [None] * (n - 1 - len(transitions))
    transitions = transitions[:max(0, n - 1)]

    srcs = [resolve_input(u, job.dir, f"{i}.mp4") for i, u in enumerate(p.inputs)]
    dst = os.path.join(job.out_dir, "concat.mp4")

    # 统一规格基准：显式参数 > 第一段实际参数
    w0, h0 = video_resolution(srcs[0])
    w = _even(p.width or w0)
    h = _even(p.height or h0)
    fps = p.fps or probe_fps_str(srcs[0])

    if p.normalize:
        norms = []
        for i, sp in enumerate(srcs):
            np_ = os.path.join(job.dir, f"norm_{i}.mp4")
            _normalize_clip(job, sp, np_, w, h, fps, p.quality, p.preset, fit=p.fit)
            norms.append(np_)
    else:
        norms = srcs

    if n == 1:
        shutil.copyfile(norms[0], dst)
        return {"files": [_register_output(job, dst)]}

    if not any(transitions):
        # 全硬切：concat 解复用器直接 copy（无二次编码）
        listfile = os.path.join(job.dir, "concat_list.txt")
        with open(listfile, "w", encoding="utf-8") as f:
            for path in norms:
                f.write(f"file '{os.path.abspath(path)}'\n")
        cmd = [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", listfile,
               "-c", "copy", "-movflags", "+faststart", dst]
        run_ffmpeg(cmd, 600, cancel_event=job.cancel_event, expect_output=dst)
        return {"files": [_register_output(job, dst)]}

    # 含转场：N 段一次性链式 filter_complex，只编码一遍输出
    D = p.transition_duration
    durs = [video_duration(x) for x in norms]
    inputs, parts = [], []
    for path in norms:
        inputs += ["-i", path]
    acc_v, acc_a, T = "[0:v]", "[0:a]", durs[0]
    for i in range(1, n):
        t = transitions[i - 1]
        vlbl, albl = f"[v{i}]", f"[a{i}]"
        if t:
            off = max(0.0, T - D)
            parts.append(f"{acc_v}[{i}:v]xfade=transition={t}:duration={D}:offset={off:.3f}{vlbl}")
            parts.append(f"{acc_a}[{i}:a]acrossfade=d={D}{albl}")
            T = T + durs[i] - D
        else:
            parts.append(f"{acc_v}[{i}:v]concat=n=2:v=1:a=0{vlbl}")
            parts.append(f"{acc_a}[{i}:a]concat=n=2:v=0:a=1{albl}")
            T = T + durs[i]
        acc_v, acc_a = vlbl, albl
    cmd = [FFMPEG, "-y"] + inputs + [
        "-filter_complex", ";".join(parts), "-map", acc_v, "-map", acc_a,
        *encode_args(quality=p.quality, preset=p.preset),
        "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
        "-movflags", "+faststart", dst]
    run_ffmpeg(cmd, 1800, progress_cb=_progress_cb(job, T),
               cancel_event=job.cancel_event, expect_output=dst)
    return {"files": [_register_output(job, dst)]}


# ------------------------------------------------------------------
# 定格视频（对应 _generate_freeze_video_from_plan + _make_silent_audio）
# ------------------------------------------------------------------

def op_freeze(job: Job, p) -> dict:
    base = resolve_input(p.base_image, job.dir, "base.png")
    if p.audio:
        audio = resolve_input(p.audio, job.dir, "voice.audio")
    else:
        audio = os.path.join(job.dir, "silence.mp3")
        cmd = [FFMPEG, "-y", "-f", "lavfi", "-i",
               "anullsrc=channel_layout=stereo:sample_rate=44100",
               "-t", f"{max(0.1, p.duration):.3f}", "-c:a", "libmp3lame", "-q:a", "9", audio]
        run_ffmpeg(cmd, 60, cancel_event=job.cancel_event, expect_output=audio)

    cmd = [FFMPEG, "-y", "-loop", "1", "-i", base, "-i", audio]
    for i, ov in enumerate(p.overlays):
        cmd += ["-loop", "1", "-i", resolve_input(ov.image, job.dir, f"ov{i}.png")]

    filter_parts = [f"[0:v]fps={p.fps}[base0]"]
    last = "[base0]"
    for i, ov in enumerate(p.overlays):
        ov_in = f"[{i + 2}:v]"
        if ov.prefilter:
            filter_parts.append(f"{ov_in}{ov.prefilter}[pf{i}]")
            ov_in = f"[pf{i}]"
        opts = f"x='{ov.x}':y='{ov.y}'"
        if ov.enable:
            opts += f":enable='{ov.enable}'"
        filter_parts.append(f"{last}{ov_in}overlay={opts}[v{i}]")
        last = f"[v{i}]"

    dst = os.path.join(job.out_dir, "freeze.mp4")
    cmd += ["-filter_complex", ";".join(filter_parts),
            "-map", last, "-map", "1:a",
            *encode_args(quality=p.quality, tune="stillimage"),
            "-t", str(p.duration), "-shortest",
            "-c:a", "aac", "-b:a", p.audio_bitrate,
            "-movflags", "+faststart", dst]
    run_ffmpeg(cmd, 900, progress_cb=_progress_cb(job, p.duration),
               cancel_event=job.cancel_event, expect_output=dst)
    return {"files": [_register_output(job, dst)]}


# ------------------------------------------------------------------
# 视频叠加（对应 _generate_overlays_over_video / _overlay_group_on_video / _overlay_arrow_final）
# ------------------------------------------------------------------

def op_overlay_video(job: Job, p) -> dict:
    video = resolve_input(p.video, job.dir, "0.mp4")
    dur = video_duration(video)
    cmd = [FFMPEG, "-y", *hwaccel_input_args(), "-i", video]

    idx = 1
    filter_parts = []
    last = "[0:v]"
    if p.fps:
        filter_parts.append(f"[0:v]fps={p.fps}[bv]")
        last = "[bv]"
    if p.base_image:
        cmd += ["-loop", "1", "-i", resolve_input(p.base_image, job.dir, "base.png")]
        en = f":enable='{p.base_enable}'" if p.base_enable else ""
        filter_parts.append(f"{last}[{idx}:v]overlay=0:0{en}[s0]")
        last = "[s0]"
        idx += 1
    for i, ov in enumerate(p.overlays):
        cmd += ["-loop", "1", "-i", resolve_input(ov.image, job.dir, f"ov{i}.png")]
        ov_in = f"[{idx}:v]"
        pf = ov.prefilter or "format=rgba"
        filter_parts.append(f"{ov_in}{pf}[pf{i}]")
        opts = f"x='{ov.x}':y='{ov.y}'"
        if ov.enable:
            opts += f":enable='{ov.enable}'"
        filter_parts.append(f"{last}[pf{i}]overlay={opts}[o{i}]")
        last = f"[o{i}]"
        idx += 1

    audio_args = (["-c:a", "copy"] if p.audio == "copy"
                  else ["-c:a", "aac", "-b:a", "192k"])
    dst = os.path.join(job.out_dir, "overlaid.mp4")
    cmd += ["-filter_complex", ";".join(filter_parts),
            "-map", last, "-map", "0:a?",
            *encode_args(quality=p.quality, preset=p.preset),
            *audio_args, "-t", str(dur), "-shortest",
            "-movflags", "+faststart", dst]
    run_ffmpeg(cmd, 900, progress_cb=_progress_cb(job, dur),
               cancel_event=job.cancel_event, expect_output=dst)
    return {"files": [_register_output(job, dst)]}


# ------------------------------------------------------------------
# 配音混入（对应 _mix_end_voiceover）—— 视频流 copy，轻负载
# ------------------------------------------------------------------

def op_mix_voiceover(job: Job, p) -> dict:
    video = resolve_input(p.video, job.dir, "0.mp4")
    voice = resolve_input(p.audio, job.dir, "voice.audio")
    dur = video_duration(video)
    delay_ms = int(max(0.0, p.start) * 1000)
    if has_audio(video):
        fc = (f"[1:a]adelay={delay_ms}|{delay_ms},volume={p.voice_volume}[vo];"
              f"[0:a]volume={p.bg_volume}[bg];"
              f"[bg][vo]amix=inputs=2:duration=first:dropout_transition=0[outa]")
    else:
        fc = f"[1:a]adelay={delay_ms}|{delay_ms},volume={p.voice_volume}[outa]"
    dst = os.path.join(job.out_dir, "voiceover.mp4")
    cmd = [FFMPEG, "-y", "-i", video, "-i", voice,
           "-filter_complex", fc, "-map", "0:v:0", "-map", "[outa]",
           "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-t", str(dur),
           "-movflags", "+faststart", dst]
    run_ffmpeg(cmd, 600, cancel_event=job.cancel_event, expect_output=dst)
    return {"files": [_register_output(job, dst)]}


# ------------------------------------------------------------------
# BGM 混音（对应 _mix_bgm）—— 视频流 copy，轻负载
# ------------------------------------------------------------------

def op_mix_bgm(job: Job, p) -> dict:
    video = resolve_input(p.video, job.dir, "0.mp4")
    bgm = resolve_input(p.bgm, job.dir, "bgm.audio")
    dur = video_duration(video)
    afade = ""
    if p.fade_in > 0:
        afade += f",afade=t=in:st=0:d={p.fade_in:.2f}"
    if p.fade_out > 0:
        st = max(0.0, dur - p.fade_out)
        afade += f",afade=t=out:st={st:.2f}:d={p.fade_out:.2f}"
    if p.keep_voice and has_audio(video):
        fc = (f"[1:a]atrim=0:{dur},volume={p.volume}{afade}[bgm];"
              f"[0:a][bgm]amix=inputs=2:duration=first:dropout_transition=2[outa]")
    else:
        fc = f"[1:a]atrim=0:{dur},volume={p.volume}{afade}[outa]"
    dst = os.path.join(job.out_dir, "bgm_mixed.mp4")
    cmd = [FFMPEG, "-y", "-i", video, "-stream_loop", "-1", "-i", bgm,
           "-filter_complex", fc, "-map", "0:v:0", "-map", "[outa]",
           "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-t", str(dur),
           "-movflags", "+faststart", dst]
    run_ffmpeg(cmd, 600, cancel_event=job.cancel_event, expect_output=dst)
    return {"files": [_register_output(job, dst)]}


# ------------------------------------------------------------------
# 音频拼接 / 静音（对应 _concat_audio_files / _make_silent_audio）
# ------------------------------------------------------------------

def op_concat_audio(job: Job, p) -> dict:
    srcs = [resolve_input(u, job.dir, f"{i}.audio") for i, u in enumerate(p.inputs)]
    listfile = os.path.join(job.dir, "alist.txt")
    with open(listfile, "w", encoding="utf-8") as f:
        for path in srcs:
            f.write(f"file '{os.path.abspath(path)}'\n")
    dst = os.path.join(job.out_dir, f"audio.{p.format}")
    cmd = [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", listfile, "-c", "copy", dst]
    try:
        run_ffmpeg(cmd, 120, cancel_event=job.cancel_event, expect_output=dst)
    except FfmpegError:
        # 各段编码不一致时 copy 失败 → 回退重编码拼接
        codec = {"mp3": ["-c:a", "libmp3lame", "-q:a", "4"],
                 "m4a": ["-c:a", "aac", "-b:a", "192k"],
                 "wav": ["-c:a", "pcm_s16le"]}[p.format]
        cmd = [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", listfile, *codec, dst]
        run_ffmpeg(cmd, 300, cancel_event=job.cancel_event, expect_output=dst)
    return {"files": [_register_output(job, dst)]}


def op_silence(job: Job, p) -> dict:
    dst = os.path.join(job.out_dir, f"silence.{p.format}")
    codec = {"mp3": ["-c:a", "libmp3lame", "-q:a", "9"],
             "m4a": ["-c:a", "aac", "-b:a", "64k"],
             "wav": ["-c:a", "pcm_s16le"]}[p.format]
    cmd = [FFMPEG, "-y", "-f", "lavfi", "-i",
           "anullsrc=channel_layout=stereo:sample_rate=44100",
           "-t", f"{max(0.1, p.duration):.3f}", *codec, dst]
    run_ffmpeg(cmd, 60, cancel_event=job.cancel_event, expect_output=dst)
    return {"files": [_register_output(job, dst)]}
