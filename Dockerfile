# alpine 比 debian-slim 小一半多（340MB vs 888MB）—— debian 的 ffmpeg 包会拖进
# 一大堆用不上的编解码库。numpy 有 musllinux 轮子，不需要现场编译。
FROM python:3.13-alpine

RUN apk add --no-cache ffmpeg

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

ENV MUSIC_DIRS=/music \
    DATA_DIR=/data \
    PORT=8080 \
    PYTHONUNBUFFERED=1

EXPOSE 8080

# 刻意不写 VOLUME：忘记挂载 /data 时它会生成匿名卷，容器一重建就换成新卷，
# 索引静默丢失还留下孤儿卷。改成启动时明确警告（见 server.py）。

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:'+os.environ['PORT']+'/api/config').read()" || exit 1

# OCI 标签供 Docker Hub 等注册表索引
LABEL org.opencontainers.image.title="music-dedupe" \
      org.opencontainers.image.description="按音频内容找出重复音乐文件，带 Web 界面" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.source="https://github.com/jackwang009/music-dedupe"

CMD ["python", "-m", "app.server"]