# gpu-ffmpeg-service

把主项目（广告尾帧管线）里高 CPU 负载的 ffmpeg 操作卸载到 GPU 服务器的独立 HTTP 服务。
NVENC 硬编码优先，无 GPU 自动回退 libx264；同一镜像开发/生产通用，与主项目零代码依赖。

- **接口文档 / 部署 / 接入**：见 [API.md](API.md)（起服务后也可看 `/docs` Swagger UI）
- **构建**：`docker build -t gpu-ffmpeg-service .`
- **运行（GPU）**：`docker run -d --gpus all -p 9000:9000 -e API_KEY=xxx -v /data/gpu-ffmpeg:/data gpu-ffmpeg-service`
- **测试**：起容器后 `BASE=http://127.0.0.1:9000 KEY=xxx bash tests/run_api_tests.sh`（需本机有 ffmpeg/curl/python3）

目录：

```
app/            FastAPI 服务源码
  main.py       路由/鉴权/上传/下载
  ops.py        各 ffmpeg 操作（从主项目 video_pipeline.py 移植）
  ffmpeg_utils.py NVENC 探测、编码参数、执行与探测封装
  jobs.py       异步 job 管理（线程池/取消/过期清理）
  models.py     请求模型与表达式白名单校验
  config.py     环境变量配置
tests/run_api_tests.sh  端到端接口测试（22 项断言）
Dockerfile      ubuntu:22.04 + apt ffmpeg（含 nvenc），无需 CUDA 基础镜像
docker-compose.yml      GPU 服务器部署示例
```
