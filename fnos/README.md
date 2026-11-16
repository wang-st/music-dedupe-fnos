# 飞牛原生应用

参考 `minvr-clean` 的 Native 应用结构。目标系统为 fnOS **1.2.1011 及以上**，应用中心依赖 `python312`，不依赖 Docker。作者和分发者为 **wr**，主页为 <https://github.com/wang-st>。

应用标识为 `musicdedupe`，显示名称为「音乐去重」。两种架构分别生成包：

- `musicdedupe_<版本>_x86.fpk`：Linux x86_64，包括 J4125。
- `musicdedupe_<版本>_arm.fpk`：Linux ARM64 / aarch64，不包括 ARMv7 / 32 位 ARM。

版本取自根目录 `pyproject.toml`，清单的架构及 checksum 在临时目录生成，不回写模板。

从 [v0.1.2 测试版 Release](https://github.com/wang-st/music-dedupe-fnos/releases/tag/v0.1.2) 下载对应架构的 FPK 和 `SHA256SUMS.txt`。ARM 包仅支持 ARM64 / aarch64；尚无 ARM 飞牛实机测试结果。

## 已准备的应用能力

- 专用应用用户运行，音乐目录通过飞牛「访问权限」授权。
- 桌面入口走 `/app/musicdedupe` 和 Unix Socket，支持 HTTPS 桌面同源访问，不额外开放 TCP 端口。
- 仅允许网关标记为管理员的请求操作应用。
- 安装时无需填写目录。从飞牛桌面点击「新建扫描」，使用官方目录选择器选择并授权文件夹；支持多个位置及浏览已授权目录，后端以实时系统授权范围核验路径。
- 安装使用包内 NumPy 轮子和 FFmpeg/ffprobe，不在 NAS 上编译或访问 PyPI。
- 默认不自动扫描；页面默认按最新发现排序，仍保留浏览器里的手动排序选择。
- 安装、升级沿用共享目录中的配置和数据。停止时结束本应用及其 FFmpeg 子进程。
- 卸载脚本不删除音乐文件、共享目录或回收站。

## 目录和数据

| 内容 | 安装后位置 |
| --- | --- |
| 程序、静态页面、桌面入口 | `${TRIM_APPDEST}` |
| Python venv、PID、运行日志 | `${TRIM_PKGVAR}` |
| 上次扫描范围 | SQLite 索引中的 `scan_roots`；旧安装向导配置仍可兼容读取 |
| SQLite 索引、算法设置、封面、回收站 | `musicdedupe` 共享目录中的 `data/` |
| 日志 | `${TRIM_PKGVAR}/service.log` |

从 Docker 迁移时，不要让两套服务同时使用一个索引库。此版本不自动移动原 Docker 的数据；音乐目录可继续使用原路径，新数据目录需要自行选择迁移或重新扫描。

## 打包前需要的组件

当前锁定 NumPy **2.2.6** 与 FFmpeg **n9.0.2-57-gd838f9f9ae**（2026-11-15 LGPL 构建）。版本、上游 URL 与 SHA-256 保存在 `runtime-lock.json`。两种架构的离线安装、解码与真实音频指纹比对已在 Linux 容器中验证，fnOS 实机仍需单独验收。

重新准备组件时执行：

```bash
python3 fnos/prepare_runtime.py
```

脚本只下载锁定文件，校验 SHA-256 后复制未修改的二进制，并准备许可文本、NumPy sdist、对应 FFmpeg 源码及上游构建脚本。可用 `--cache` 复用下载缓存，或用 `--arch x86` / `--arch arm` 单独准备。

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

`ffmpeg` 与 `ffprobe` 应使用适配目标 fnOS 的 Linux ELF64 二进制。优先选择依赖完整、可重分发的构建；仅通过 ELF 架构校验不能证明其动态库在 NAS 上可用，需要实机运行验证。不要使用 macOS 二进制，也不要将 x86 二进制改文件名当作 ARM 版本。

NumPy 轮子可在能访问 PyPI 的电脑上下载，无须运行目标架构代码：

```bash
python3 -m pip download --only-binary=:all: --no-deps \
  --platform manylinux2014_x86_64 --python-version 3.12 --implementation cp --abi cp312 \
  numpy==2.2.6 -d fnos/runtime/x86/wheels

python3 -m pip download --only-binary=:all: --no-deps \
  --platform manylinux2014_aarch64 --python-version 3.12 --implementation cp --abi cp312 \
  numpy==2.2.6 -d fnos/runtime/arm/wheels
```

`THIRD_PARTY_NOTICES.txt` 附组件版权和实际许可文本；NumPy 的轮子本身也保留其许可文件。`SOURCE_INFO.txt` 记录每个二进制的版本、下载地址、SHA-256、FFmpeg 构建参数、对应源码地址与所需的重建材料。采用 GPL/LGPL 构建时，应按实际构建的条款提供对应源码，不以一句上游主页链接代替。

这些依赖材料必须随所选组件一起准备，不能沿用 miNVR 的 x86 专用组件充当 ARM 依赖。

## 生成 FPK

需要 Python 3.11+。打包本身仅用标准库，不运行包内 Linux 二进制，也不需要安装 NumPy。

```bash
# 同时生成 x86_64 和 ARM64 包
python3 fnos/build.py

# 先只生成用于 J4125 验证的 x86 包
python3 fnos/build.py --arch x86

# ARM64 包
python3 fnos/build.py --arch arm
```

默认输出到 `dist/fnos/`，也可用 `--runtime-dir` 指定运行组件目录、`--output` 指定产物目录。脚本会先检查所有目标架构的输入；缺依赖时不生成声称支持该架构的包。

应用使用发布者提供的 64×64 / 256×256 PNG 图标，原样保存在 `fnos/ui/images/icon_64.png` 和 `icon_256.png`。打包时同时用于桌面入口和 FPK 的 `ICON.PNG` / `ICON_256.PNG`，无需生成或缩放。

## 上架前的验证与资料

已准备 x86_64 / ARM64 测试 FPK。运行组件此前在 Linux 容器中完成离线安装与真实音频比对，x86 原生服务流程也完成非 root Linux 容器验证。源码测试及容器验证不能代替飞牛实机验收；尚未在应用市场发布。

1. **x86 实机**：fnOS 1.2.1011 安装 `python312`，检查安装、应用内选择并授权目录、桌面访问、试听拖动、扫描中处理结果、删除恢复、停止启动、升级保留数据、卸载保留共享目录。选择器须从飞牛桌面或支持该能力的飞牛客户端打开，普通独立浏览器页可浏览已授权目录。
2. **ARM 实机**：需要可安装第三方应用的 ARM64 飞牛设备或测试环境，确认该平台提供 `python312`。未测试前不要把 ARM 包描述为已验证。
3. **应用市场资料**：开发者账号内申请/确认 `musicdedupe` 标识，提供中文简介、详细说明、更新日志、分类及功能截图；已使用发布者提供的图标。
4. **第三方组件**：补齐两种架构的二进制、许可、来源和对应源码材料。
5. **审核**：使用提交时的官方工具和平台要求校验 FPK；源工程的组包脚本不能代替应用市场审核。生命周期和包结构参考 miNVR，需结合设备和开发者后台确认。

发布者主页为 <https://github.com/wang-st>，原生应用源码与反馈仓库为 <https://github.com/wang-st/music-dedupe-fnos>。应用内「关于」提供赞赏码、作者主页与问题/建议入口。尚未提交应用市场；0.1.2 x86_64 / ARM64 测试包已包含「关于」、赞赏码、作者主页与新仓库反馈入口，仍需飞牛实机验收。

## 应用内目录选择

清单声明 `micro_app=true`，资源声明 `trim.file.sharedAccess` 和 `trim.file.path`。前端使用随包提供的官方 `@trimjs/web-app` 0.6.0 SDK，不在运行时从 CDN 下载。服务端经系统 Unix Socket 调用 `trim.file.getSharedAccessibleFolders` 检查目录授权，使用 `trim.file.convertPath` 生成展示路径；`TRIM_API_TOKEN` 仅在后端使用，不落盘、不返回前端。

每次扫描前可添加、移除或下钻选择目录，实际开始扫描后记住选择。重复选择父子目录会合并为父目录范围。Docker/独立运行模式只能选择 `MUSIC_DIRS` 挂载范围内的子目录，不能通过页面扩大部署方授予的访问范围。

0.1.1 x86 测试包包含应用内目录选择、新版界面，以及目录切换的缓存、恢复范围和歌曲列表刷新修复。旧 0.1.0 测试包不包含这些更新；两个版本的测试包都仍需飞牛实机验收。


## 适配版本与 SDK

- 原生包最低系统版本声明为 **fnOS 1.2.1011**，包含 x86_64（J4125）和 ARM64 两套离线组件；ARMv7 不在支持范围。系统需提供应用中心的 `python312`。这是目标适配范围，尚不能视为所有设备均通过实机验收。
- 根据 [飞牛官方共享目录授权文档](https://developer.fnnas.com/api/authorization/shared-access) 和 [路径转换文档](https://developer.fnnas.com/api/authorization/path-convert)，所用开放接口要求 fnOS **1.2.0401+**、飞牛客户端 App **1.34.0+**。本应用的最低系统版本仍保持 1.2.1011；移动端打开目录选择器时需满足客户端版本要求。
- 前端唯一直接接入的系统 SDK 为 **`@trimjs/web-app` 0.6.0**，原样随包提供 ES module，使用 `TrimApp`、`ready()`、`isStandaloneWeb` 和 `pickSharedFile()`。需从飞牛桌面或支持该接口的客户端内打开。独立浏览器页面目前只能浏览已有授权目录，新增授权请从飞牛桌面打开。
- 后端直接通过 Python 标准库访问系统开放 API，没有引入额外的后端 SDK。调用 `trim.file.getSharedAccessibleFolders` 与 `trim.file.convertPath`，分别使用 `trim.file.sharedAccess`、`trim.file.path` 权限。
- 算法运行组件为 Python **3.12**、NumPy **2.2.6**、FFmpeg/ffprobe **n9.0.2-57-gd838f9f9ae**。SDK 版本、客户端版本、系统版本分别管理，不能混为同一版本号。

## 目录切换的缓存与恢复行为

每个文件的分析结果记录所用参数签名。更换目录后仍按文件签名判断缓存有效性；旧版数据库没有该字段，升级时保留索引和回收站，但首次扫描所选范围会重新分析一次，之后继续增量扫描。

恢复回收站文件不会扩大当前扫描范围：范围外文件正常恢复到原位置，等以后扫描该位置时再进入结果。当前范围内的恢复仍立即更新列表。切换范围会清空旧列表及选择状态，歌曲列表在扫描中和完成时同步刷新。
