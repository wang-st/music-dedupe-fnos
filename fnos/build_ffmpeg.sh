#!/bin/sh
set -eu

# FFmpeg 自身静态链接，系统 libc 和 zlib 使用 fnOS 提供的版本。
source_archive=$1
output=$2
if [ "$(uname -m)" = x86_64 ] && ! command -v nasm >/dev/null; then
    dnf install -y nasm
fi
if [ ! -f /usr/include/zlib.h ]; then
    dnf install -y zlib-devel
fi

mkdir -p /tmp/musicdedupe-ffmpeg
cd /tmp/musicdedupe-ffmpeg
tar -xf "$source_archive" --strip-components=1

./configure \
    --disable-everything --disable-autodetect --disable-network \
    --disable-doc --disable-debug --disable-ffplay --disable-avdevice \
    --enable-static --disable-shared --enable-version3 --enable-zlib \
    --enable-ffmpeg --enable-ffprobe \
    --enable-protocol=file,pipe \
    --enable-demuxer=aac,loas,mp3,flac,mov,wav,ogg,asf,asf_o,ape,aiff,dsf,iff,wv,tta,matroska \
    --enable-decoder='aac,aac_fixed,aac_latm,alac,ape,flac,mp1,mp1float,mp2,mp2float,mp3,mp3float,mp3on4,mp3on4float,opus,vorbis,pcm_*,adpcm_*,wmav1,wmav2,wmapro,wmalossless,wmavoice,dsd_*,dst,wavpack,tta,ac3,ac3_fixed,eac3,dca,mlp,truehd' \
    --enable-decoder=mjpeg,mjpegb,png,apng,bmp,gif,webp,tiff \
    --enable-parser=aac,aac_latm,mpegaudio,flac,opus,ac3,dca,mlp,mjpeg,png \
    --enable-encoder=pcm_f32le,mjpeg \
    --enable-muxer=pcm_f32le,image2,image2pipe \
    --enable-filter=aresample,silenceremove,scale

make -j"$(nproc)" ffmpeg ffprobe
mkdir -p "$output/bin" "$output/licenses"
install -m 755 ffmpeg ffprobe "$output/bin/"
cp COPYING.LGPLv3 "$output/licenses/ffmpeg-LGPL-3.0.txt"
cp COPYING.GPLv3 "$output/licenses/GPL-3.0.txt"
./ffmpeg -buildconf > "$output/ffmpeg-buildconf.txt" 2>&1
readelf -d ffmpeg ffprobe > "$output/ffmpeg-linked-libraries.txt"
