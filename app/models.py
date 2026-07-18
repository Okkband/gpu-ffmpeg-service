"""请求/响应模型。所有媒体输入统一为字符串：
- "https://..." / "http://..."  服务端下载
- "upload://<upload_id>"        先经 POST /v1/uploads 上传的文件
"""

import re
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

# overlay 的 x/y/enable 表达式白名单：ffmpeg expr 语法（t/w/h/W/H、四则、逗号函数 min/max/between 等）。
# 禁止引号/分号/方括号，杜绝从单引号包裹里逃逸改写 filtergraph。
_EXPR_RE = re.compile(r"^[0-9a-zA-Z_+\-*/%.,()<>=!? ]*$")
# prefilter 是一小段滤镜链（如 format=rgba、fade=...:alpha=1、rotate=...:c=none@0），
# 允许 = : @ '，仍禁分号/方括号（不能新开滤镜图分支或引用别的流）。
_PREFILTER_RE = re.compile(r"^[0-9a-zA-Z_+\-*/%.,()<>=!?:=@' ]*$")


def _check_expr(v: str, what: str) -> str:
    if v and not _EXPR_RE.match(v):
        raise ValueError(f"{what} 含非法字符（只允许 ffmpeg 表达式语法，禁止引号/分号/方括号）")
    return v


class OverlaySpec(BaseModel):
    """一层贴图。x/y 为像素表达式（可用 t、main_w/main_h=W/H、overlay 宽高 w/h）。"""
    image: str = Field(description="贴图输入（URL 或 upload://id），建议透明 PNG")
    x: str = "0"
    y: str = "0"
    enable: Optional[str] = Field(None, description="显示时段表达式，如 between(t,1.5,4.0)")
    prefilter: Optional[str] = Field(None, description="叠加前对贴图的滤镜链，默认 format=rgba")

    @field_validator("x", "y")
    @classmethod
    def _vxy(cls, v):
        return _check_expr(v, "x/y")

    @field_validator("enable")
    @classmethod
    def _ven(cls, v):
        return _check_expr(v or "", "enable") or None

    @field_validator("prefilter")
    @classmethod
    def _vpf(cls, v):
        if v and not _PREFILTER_RE.match(v):
            raise ValueError("prefilter 含非法字符（禁止分号/方括号）")
        return v


class BaseJobRequest(BaseModel):
    callback_url: Optional[str] = Field(None, description="job 结束后 POST 结果 JSON 到此 URL")


class ProbeRequest(BaseModel):
    input: str


class FrameRequest(BaseModel):
    input: str
    time: float = Field(0.1, ge=0, description="定位秒数")
    from_end: bool = Field(True, description="true=time 表示距片尾秒数（-sseof，取真末帧更稳）")
    format: str = Field("png", pattern="^(png|jpg)$")


class NormalizeRequest(BaseJobRequest):
    input: str
    width: Optional[int] = Field(None, ge=2, le=8192, description="目标宽；不给则用源宽")
    height: Optional[int] = Field(None, ge=2, le=8192)
    fps: Optional[str] = Field(None, description="目标帧率（'30' 或 '30000/1001'）；不给则保源帧率(≤60)")
    quality: int = Field(18, ge=1, le=51, description="x264 CRF / NVENC CQ")
    preset: str = "veryfast"
    audio_bitrate: str = "192k"
    fit: Literal["contain", "cover"] = Field(
        "contain", description="contain=保比缩放+黑边居中填满（默认，向后兼容）；cover=保比放大+居中裁切铺满，无黑边")

    @field_validator("fps")
    @classmethod
    def _vfps(cls, v):
        if v and not re.match(r"^\d+(/\d+)?$", v):
            raise ValueError("fps 须形如 '30' 或 '30000/1001'")
        return v


class ConcatRequest(BaseJobRequest):
    inputs: List[str] = Field(min_length=1, max_length=16)
    transitions: Optional[List[Optional[str]]] = Field(
        None, description="相邻两段的转场，长度 = len(inputs)-1；null=硬切，或 xfade 名（fade/slideleft/...）")
    transition_duration: float = Field(0.5, gt=0, le=5)
    width: Optional[int] = Field(None, ge=2, le=8192, description="统一规格宽；默认取第一段")
    height: Optional[int] = Field(None, ge=2, le=8192)
    fps: Optional[str] = None
    quality: int = Field(18, ge=1, le=51)
    preset: str = "veryfast"
    normalize: bool = Field(True, description="false=各段已同规格，硬切直接 copy 拼接（最快）")
    fit: Literal["contain", "cover"] = Field(
        "contain", description="normalize=true 时各段的归一方式；contain=黑边填满（默认），cover=裁切铺满无黑边")

    @field_validator("transitions")
    @classmethod
    def _vt(cls, v):
        allowed = {"fade", "slideleft", "slideright", "slideup", "slidedown",
                   "circleopen", "circleclose", "dissolve", "wipeleft", "wiperight",
                   "smoothleft", "smoothright", "fadeblack", "fadewhite"}
        for t in (v or []):
            if t is not None and t not in allowed:
                raise ValueError(f"不支持的转场 '{t}'，可选: {sorted(allowed)}")
        return v

    @field_validator("fps")
    @classmethod
    def _vfps(cls, v):
        if v and not re.match(r"^\d+(/\d+)?$", v):
            raise ValueError("fps 须形如 '30' 或 '30000/1001'")
        return v


class FreezeRequest(BaseJobRequest):
    base_image: str = Field(description="拍平底图（含静态图层），通常为定格帧合成图")
    duration: float = Field(gt=0, le=600, description="定格段时长（秒）")
    audio: Optional[str] = Field(None, description="配音音频；不给则自动铺等长静音")
    overlays: List[OverlaySpec] = Field(default_factory=list, max_length=32)
    fps: int = Field(30, ge=1, le=60)
    quality: int = Field(18, ge=1, le=51)
    audio_bitrate: str = "128k"


class OverlayVideoRequest(BaseJobRequest):
    video: str
    overlays: List[OverlaySpec] = Field(min_length=1, max_length=32)
    base_image: Optional[str] = Field(
        None, description="可选：先全画幅叠一张底图（黑屏渐显场景），enable 用 base_enable")
    base_enable: Optional[str] = None
    fps: Optional[int] = Field(None, ge=1, le=60, description="给定则先把主视频重采样到该帧率")
    quality: int = Field(18, ge=1, le=51)
    preset: str = "veryfast"
    audio: str = Field("copy", pattern="^(copy|aac)$", description="音轨处理：copy=原样，aac=重编码192k")

    @field_validator("base_enable")
    @classmethod
    def _vbe(cls, v):
        return _check_expr(v or "", "base_enable") or None


class MixVoiceoverRequest(BaseJobRequest):
    video: str
    audio: str = Field(description="人声配音")
    start: float = Field(0, ge=0, description="配音从视频第几秒起播")
    voice_volume: float = Field(1.6, ge=0, le=5)
    bg_volume: float = Field(0.6, ge=0, le=5, description="原音轨压低倍率（源无音轨时忽略）")


class MixBgmRequest(BaseJobRequest):
    video: str
    bgm: str
    volume: float = Field(0.6, ge=0, le=2)
    fade_in: float = Field(0, ge=0, le=30)
    fade_out: float = Field(0, ge=0, le=30)
    keep_voice: bool = Field(True, description="true=BGM 与原音轨混音；false=直接替换原音轨")


class ConcatAudioRequest(BaseJobRequest):
    inputs: List[str] = Field(min_length=1, max_length=64)
    format: str = Field("mp3", pattern="^(mp3|m4a|wav)$")


class SilenceRequest(BaseJobRequest):
    duration: float = Field(gt=0, le=600)
    format: str = Field("mp3", pattern="^(mp3|m4a|wav)$")
