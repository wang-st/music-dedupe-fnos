# 飞牛原生应用

目标系统为 fnOS **1.2.1011 及以上**，安装前需要在应用中心安装 `python312`。作者和分发者为 **wr**，主页为 <https://github.com/wang-st>。

应用标识为 `musicdedupe`，显示名称为「音乐去重」。两种架构分别生成包：

- `musicdedupe_<版本>_x86.fpk`：Linux x86_64，包括 J4125。
- `musicdedupe_<版本>_arm.fpk`：Linux ARM64 / aarch64，不包括 ARMv7 / 32 位 ARM。

版本取自根目录 `pyproject.toml`，清单的版本和架构在临时目录生成，checksum 和签名由官方 fnpack 处理，不回写模板。

从 [v0.1.5 测试版 Release](https://github.com/wang-st/music-dedupe-fnos/releases/tag/v0.1.5) 下载 x86_64 或 ARM64 FPK 和 `SHA256SUMS.txt`。ARM64 包适用于 aarch64，尚无 ARM 飞牛实机测试结果。

## 已准备的应用能力

- 专用应用用户运行，音乐目录通过飞牛「访问权限」授权。
- 桌面入口走 `/app/musicdedupe` 和 Unix Socket，支持 HTTPS 桌面同源访问，不额外开放 TCP 端口。
- 仅允许网关标记为管理员的请求操作应用。
- 安装时无需填写目录。从飞牛桌面点击「新建扫描」，使用官方目录选择器选择并授权文件夹；支持多个位置及浏览已授权目录，后端以实时系统授权范围核验路径。
- 安装使用包内 NumPy 轮子和 FFmpeg/ffprobe，不在 NAS 上编译或访问 PyPI。
- 默认不自动扫描；页面默认按最新发现排序，仍保留浏览器里的手动排序选择。
- 安装、升级沿用共享目录中的配置和数据。停止时结束本应用及其 FFmpeg 子进程。
- 卸载脚本不删除音乐文件或共享目录。

## 目录和数据

| 内容 | 安装后位置 |
| --- | --- |
| 程序、静态页面、桌面入口 | `${TRIM_APPDEST}` |
| Python venv、PID、运行日志 | `${TRIM_PKGVAR}` |
| 上次扫描范围 | SQLite 索引中的 `scan_roots`；旧安装向导配置仍可兼容读取 |
| SQLite 索引、算法设置、应用内日志 | `musicdedupe` 共享目录中的 `data/index.db` |
| 封面缓存 | 同一共享目录中的 `data/covers/` |
| 安装和启动诊断、服务输出 | `${TRIM_PKGVAR}/service.log` |

## 打包前需要的组件

当前锁定 NumPy **2.2.6** 与 FFmpeg **n9.0.2-57-gd838f9f9ae** 对应源码（LGPL v3），使用项目专用的精简构建 `musicdedupe-audio`。版本、上游源码 URL 与 SHA-256 保存在 `runtime-lock.json`。

开发机需要 Docker（macOS 可使用 Docker Desktop），并支持运行两个目标架构的 Linux 容器。重新准备组件时执行：

```bash
python3 fnos/prepare_runtime.py
```

脚本校验锁定的 FFmpeg 源码和 NumPy 文件，优先复用之前准备的本地文件。通过对应架构的 manylinux 2.28 容器执行 `build_ffmpeg.sh`，不再下载包含完整视频功能的 FFmpeg 二进制。可用 `--cache` 指定下载缓存，或用 `--arch x86` / `--arch arm` 单独准备。

精简构建保留当前扫描所需的音频解码格式、`silenceremove`、PCM 输出、`ffprobe` 的 JSON 元数据及 JPEG/PNG 等封面解码和缩放。禁用网络协议、硬件视频加速、视频专用编解码器以及 ffplay；MP4 中的音轨仍可分析，但不再为普通视频流解码画面生成封面。保留 x86/ARM64 的 CPU SIMD 优化。精简后的二进制仍随 FPK 分发，NAS 安装和升级不需要联网获取 FFmpeg。

运行组件按架构放置在 `fnos/runtime/`，该目录不提交 Git：

```text
fnos/runtime/
├── x86/
│   ├── bin/ffmpeg
│   ├── bin/ffprobe
│   ├── wheels/numpy-2.2.6-cp312-cp312-manylinux*_x86_64.whl
│   ├── THIRD_PARTY_NOTICES.txt
│   └── SOURCE_INFO.txt
└── arm/
    ├── bin/ffmpeg
    ├── bin/ffprobe
    ├── wheels/numpy-2.2.6-cp312-cp312-manylinux*_aarch64.whl
    ├── THIRD_PARTY_NOTICES.txt
    └── SOURCE_INFO.txt
```

`ffmpeg` 与 `ffprobe` 是对应目标架构的 Linux ELF64 二进制，静态链接 FFmpeg 自身库，使用系统 glibc（2.28 以上）和 zlib。包内保存 `ffmpeg-buildconf.txt`、链接库记录和精简构建标识。仅通过 ELF 架构校验无法证明所有音频和封面功能均正常，需要进行目标设备测试。旧全量 FFmpeg 运行目录需重新准备。

NumPy 轮子可在能访问 PyPI 的电脑上下载，无须运行目标架构代码：

```bash
python3 -m pip download --only-binary=:all: --no-deps \
  --platform manylinux2014_x86_64 --python-version 3.12 --implementation cp --abi cp312 \
  numpy==2.2.6 -d fnos/runtime/x86/wheels

python3 -m pip download --only-binary=:all: --no-deps \
  --platform manylinux2014_aarch64 --python-version 3.12 --implementation cp --abi cp312 \
  numpy==2.2.6 -d fnos/runtime/arm/wheels
```

`THIRD_PARTY_NOTICES.txt` 附组件版权和实际许可文本；NumPy 的轮子本身也保留其许可文件。`SOURCE_INFO.txt` 记录二进制 SHA-256、构建镜像和配套源码的来源，具体配置参数保存在 `ffmpeg-buildconf.txt`。开发机的 `sources/` 保留锁定源码、重建脚本和 NumPy sdist，用于单独生成发布附件，不放入 FPK。

这些依赖材料必须随所选组件一起准备，不能沿用 miNVR 的 x86 专用组件充当 ARM 依赖。

## 生成 FPK

需要 Python 3.11+ 和支持应用签名的官方 [fnpack](https://developer.fnnas.com/docs/cli/fnpack)（1.3.4 或更新版本）。将 fnpack 加入 `PATH`，通过 `fnpack build --help` 确认支持签名选项。脚本不运行包内 Linux 二进制，也不需要在打包电脑上安装 NumPy。

正式发布前，从飞牛开发者平台取得开发者证书，并通过 fnpack 导入私钥和证书（以下为示例路径）：

```bash
fnpack cert import -key ~/developer.key -crt ~/developer.crt
fnpack cert status
```

私钥和证书存放在仓库外，不复制进 FPK。`developer.csr` 是证书申请文件，不能代替开发者平台签发的证书。

然后生成签名包：

```bash
# 同时生成 x86_64 和 ARM64 包
python3 fnos/build.py

# 先只生成用于 J4125 验证的 x86 包
python3 fnos/build.py --arch x86

# ARM64 包
python3 fnos/build.py --arch arm
```

仅用于本地调试时，可显式跳过签名：

```bash
python3 fnos/build.py --arch x86 --nosign
```

无签名包不能提交应用市场。

默认输出到 `dist/fnos/`，也可用 `--runtime-dir` 指定运行组件目录、`--output` 指定产物目录。脚本会先检查所有目标架构的输入；缺依赖时不生成声称支持该架构的包。

打包同时生成一个独立的 `musicdedupe_<版本>_third-party-sources.tar.gz` 附件，两个架构共用。正式发布时将该附件与 FPK 上传到同一版本的 Release，并确认 FPK 内 `runtime/SOURCE_INFO.txt` 记录的源码下载地址可访问。安装用户只需下载对应架构的 FPK，无须下载源码附件；许可文本及配套源码获取说明仍保留在 FPK 中。

脚本为每个架构生成独立的临时项目目录，包含 `manifest`、`app/`、`app/ui/`、`cmd/`、`config/`、`wizard/` 及两个顶层图标，并在该目录调用 `fnpack build`。安装后的应用代码与运行组件布局不变。

应用使用发布者提供的 64×64 / 256×256 PNG 图标，原样保存在 `fnos/ui/images/icon_64.png` 和 `icon_256.png`。打包时同时用于桌面入口和 FPK 的 `ICON.PNG` / `ICON_256.PNG`，无需生成或缩放。

## 上架前的验证与资料

已在 Linux 测试环境验证两种架构的离线安装、解码与音频指纹比对，以及 x86 服务以普通用户运行的流程。x86_64 和 ARM64 FPK 的飞牛实机验收仍待完成。

1. **x86 实机**：fnOS 1.2.1011 安装 `python312`，检查安装、应用内选择并授权目录、桌面访问、试听拖动、扫描中处理结果、永久删除、停止启动、升级保留数据、卸载保留共享目录。选择器须从飞牛桌面或支持该能力的飞牛客户端打开，普通独立浏览器页可浏览已授权目录。
2. **ARM 实机**：需要可安装第三方应用的 ARM64 飞牛设备或测试环境，确认该平台提供 `python312`。未测试前不要把 ARM 包描述为已验证。
3. **应用市场资料**：开发者账号内申请/确认 `musicdedupe` 标识，提供中文简介、详细说明、更新日志、分类及功能截图；已使用发布者提供的图标。
4. **第三方组件**：补齐两种架构的二进制、许可、来源和对应源码材料。
5. **签名与审核**：使用官方 fnpack 生成带开发者签名的 FPK，再按应用市场提交要求完成审核；本地打包成功不能代替实机验收和应用市场审核。

发布者主页为 <https://github.com/wang-st>，原生应用源码与反馈仓库为 <https://github.com/wang-st/music-dedupe-fnos>。应用内「关于」提供赞赏码、作者主页与问题/建议入口。尚未提交应用市场；0.1.2 x86_64 / ARM64 测试包已包含「关于」、赞赏码、作者主页与新仓库反馈入口，仍需飞牛实机验收。

## 应用内目录选择

清单声明 `micro_app=true`，资源声明 `trim.file.sharedAccess` 和 `trim.file.path`。前端使用随包提供的官方 `@trimjs/web-app` 0.6.0 SDK，不在运行时从 CDN 下载。服务端经系统 Unix Socket 调用 `trim.file.getSharedAccessibleFolders` 检查目录授权，使用 `trim.file.convertPath` 生成展示路径；`TRIM_API_TOKEN` 仅在后端使用，不落盘、不返回前端。

每次扫描前可添加、移除或下钻选择目录，实际开始扫描后记住选择。重复选择父子目录会合并为父目录范围。

0.1.1 x86 测试包包含应用内目录选择、新版界面，以及目录切换的缓存、恢复范围和歌曲列表刷新修复。旧 0.1.0 测试包不包含这些更新；两个版本的测试包都仍需飞牛实机验收。


## 适配版本与 SDK

- 原生包最低系统版本声明为 **fnOS 1.2.1011**，包含 x86_64（J4125）和 ARM64 两套离线组件；ARMv7 不在支持范围。系统需提供应用中心的 `python312`。这是目标适配范围，尚不能视为所有设备均通过实机验收。
- 根据 [飞牛官方共享目录授权文档](https://developer.fnnas.com/api/authorization/shared-access) 和 [路径转换文档](https://developer.fnnas.com/api/authorization/path-convert)，所用开放接口要求 fnOS **1.2.0401+**、飞牛客户端 App **1.34.0+**。本应用的最低系统版本仍保持 1.2.1011；移动端打开目录选择器时需满足客户端版本要求。
- 前端唯一直接接入的系统 SDK 为 **`@trimjs/web-app` 0.6.0**，原样随包提供 ES module，使用 `TrimApp`、`ready()`、`isStandaloneWeb` 和 `pickSharedFile()`。需从飞牛桌面或支持该接口的客户端内打开。独立浏览器页面目前只能浏览已有授权目录，新增授权请从飞牛桌面打开。
- 后端直接通过 Python 标准库访问系统开放 API，没有引入额外的后端 SDK。调用 `trim.file.getSharedAccessibleFolders` 与 `trim.file.convertPath`，分别使用 `trim.file.sharedAccess`、`trim.file.path` 权限。
- 算法运行组件为 Python **3.12**、NumPy **2.2.6**、FFmpeg/ffprobe **n9.0.2-57-gd838f9f9ae**。SDK 版本、客户端版本、系统版本分别管理，不能混为同一版本号。

## 目录切换与指纹缓存

每个文件的分析结果记录所用参数签名。更换目录后仍按文件签名判断缓存有效性。旧版数据库缺少参数签名时，升级保留索引，首次扫描所选范围会重新分析一次，之后继续增量扫描。

切换范围会清空旧列表及选择状态，歌曲列表在扫描中和完成时同步刷新。
