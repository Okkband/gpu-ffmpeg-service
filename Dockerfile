# GPU FFmpeg 转码服务
#
# 说明：
# - 基础镜像用 ubuntu:22.04 即可，无需 CUDA 镜像——NVENC/NVDEC 只依赖宿主驱动库，
#   由 nvidia-container-toolkit 在 `docker run --gpus all` 时按下面的
#   NVIDIA_DRIVER_CAPABILITIES 注入容器（含 libnvidia-encode/libnvcuvid）。
# - Ubuntu 22.04 apt 版 ffmpeg(4.4) 已编入 h264_nvenc/hevc_nvenc（已验证）。
# - 服务启动时自动探测 NVENC：GPU 环境用 h264_nvenc，无 GPU（如本地开发机）自动回退 libx264，
#   同一镜像两种环境都能跑。
#
# 构建：  docker build -t gpu-ffmpeg-service .
# 国内加速：docker build --build-arg APT_MIRROR=http://mirrors.aliyun.com \
#                        --build-arg PIP_INDEX=https://mirrors.aliyun.com/pypi/simple -t gpu-ffmpeg-service .
# 运行（GPU 服务器）：
#   docker run -d --name gpu-ffmpeg --gpus all -p 9000:9000 \
#     -e API_KEY=换成你的密钥 -v /data/gpu-ffmpeg:/data gpu-ffmpeg-service

FROM ubuntu:22.04

ARG APT_MIRROR=""
ARG PIP_INDEX=""
ENV DEBIAN_FRONTEND=noninteractive

RUN if [ -n "$APT_MIRROR" ]; then \
      sed -i "s|http://archive.ubuntu.com/ubuntu|${APT_MIRROR}/ubuntu|g; \
              s|http://security.ubuntu.com/ubuntu|${APT_MIRROR}/ubuntu|g; \
              s|http://ports.ubuntu.com/ubuntu-ports|${APT_MIRROR}/ubuntu-ports|g" /etc/apt/sources.list; \
    fi \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      ffmpeg python3 python3-pip ca-certificates fonts-noto-cjk tzdata \
 && rm -rf /var/lib/apt/lists/*

# nvidia-container-toolkit 依据这两个变量注入 GPU 设备与驱动库；video 能力是 NVENC/NVDEC 的关键
ENV NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=compute,video,utility

WORKDIR /srv
COPY requirements.txt .
RUN pip3 install --no-cache-dir ${PIP_INDEX:+-i ${PIP_INDEX}} -r requirements.txt

COPY app ./app

ENV DATA_DIR=/data
RUN mkdir -p /data
VOLUME /data

EXPOSE 9000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:9000/healthz',timeout=3)" || exit 1

CMD ["python3", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "9000"]
