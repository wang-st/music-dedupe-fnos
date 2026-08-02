#!/bin/sh
# 在 Apple Silicon / ARM 机器上构建 x86_64 镜像并导出成 tar，
# 用于飞牛这类 x86 NAS 上不方便直接构建的情况。
#
#   ./build-amd64.sh              # 生成 music-dedupe-amd64.tar
#   scp music-dedupe-amd64.tar 你的用户名@飞牛IP:/vol1/docker/
#   # 然后在飞牛上：
#   docker load -i /vol1/docker/music-dedupe-amd64.tar
set -e

OUT=${1:-music-dedupe-amd64.tar}

echo "构建 linux/amd64 镜像…"
docker buildx build --platform linux/amd64 -t music-dedupe:local --load .

echo "导出到 $OUT …"
docker save music-dedupe:local -o "$OUT"

NAME=$(basename "$OUT")

echo "完成：$OUT （$(du -h "$OUT" | cut -f1)）"
echo
echo "接下来："
echo "  scp $OUT 用户名@飞牛IP:/vol1/docker/"
echo "  # 在飞牛上执行："
echo "  docker load -i /vol1/docker/$NAME"
echo "  # 然后用 docker-compose.fnos.yml 启动（把 build: . 换成 image: music-dedupe:local）"
