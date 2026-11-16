# music-dedupe

按**音频内容**找出重复的音乐文件，网页上看相似率、试听、手动删除。

本仓库维护飞牛 fnOS 原生应用及相关改进。[报告问题或提出建议](https://github.com/wang-st/music-dedupe-fnos/issues/new/choose) · [作者主页](https://github.com/wang-st)。右上角「关于」可查看赞赏码和反馈入口。

文件名、ID3 标签、封面、码率、容器格式全都不可信也没关系 —— 判断只看声音本身。

[![CI](https://github.com/wang-st/music-dedupe-fnos/actions/workflows/ci.yml/badge.svg)](https://github.com/wang-st/music-dedupe-fnos/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![依赖](https://img.shields.io/badge/运行时依赖-numpy%20%2B%20ffmpeg-green)

![重复分组界面](docs/img/groups.png)

<details>
<summary><b>English summary</b></summary>

Finds duplicate music files by **audio content**, not filenames or tags. Handles the same
recording encoded differently (320k mp3 vs flac vs opus), volume changes, EQ, and loudness
normalization. Ships a web UI to review similarity scores, preview tracks, and delete manually.

- Three-layer detection: file hash → decoded-PCM hash → chroma acoustic fingerprint
- Tiered matching pipeline keeps large libraries tractable: 20,000 tracks pair up in ~21s
  (149s worst case) instead of the 6.5 hours a full pairwise comparison would take
- Deploys with Docker (340MB alpine image, amd64 + arm64), one volume for music, one for the index
- Runtime dependencies: numpy and ffmpeg. No web framework, no frontend build step

The UI and docs are in Chinese. Open an issue if you want them translated.

</details>

## 快速开始

> [!CAUTION]
> 这个服务能**删除你的音乐文件**。默认只应在**内网**使用。不要直接暴露到公网，除非设置了 `AUTH_TOKEN` 或放在带认证的反代后面。详见 [SECURITY.md](SECURITY.md)。

### 飞牛原生应用（开发中）

**飞牛原生应用**：已提供面向 fnOS 1.2.1011 的 x86_64 / ARM64 双架构源码、离线组件准备脚本和打包脚本，见 [fnos/README.md](fnos/README.md)。x86_64 / ARM64 测试包可从 [v0.1.2 Release](https://github.com/wang-st/music-dedupe-fnos/releases/tag/v0.1.2) 下载。两种架构仍待飞牛实机验收，尚未发布应用市场。

### Docker 部署

新建一个 `docker-compose.yml`，内容如下（**把音乐目录换成你自己的**）：

```yaml
services:
  music-dedupe:
    image: jackwang009/music-dedupe:latest
    container_name: music-dedupe
    ports:
      - "18080:8080"
    volumes:
      - /path/to/your/music:/music   # ← 改成你自己的音乐目录，必须可写
      - ./data:/data                 # 索引、回收站、封面缓存
    environment:
      THRESHOLD: "0.22"
      SCAN_JOBS: "8"
      SCAN_ON_START: "0"
      # 公网访问务必设 AUTH_TOKEN（openssl rand -hex 16）
      # AUTH_TOKEN: "换成你自己的随机串"
    # 文件权限不对就取消注释，改成你的 uid
    # user: "1000:1000"
    security_opt:
      - no-new-privileges:true
    read_only: true
    tmpfs:
      - /tmp
    restart: unless-stopped
```

然后：

```bash
docker compose up -d
```

打开 <http://localhost:18080>，点右上角「新建扫描」，选择要扫描的文件夹后开始。

**部署到 NAS**：飞牛 fnOS 用仓库里的 `docker-compose.fnos.yml`（路径、权限、资源限制都预设好了），详见 [docs/fnos.md](docs/fnos.md)。群晖 / 威联通同理，把路径换成对应的共享文件夹即可。

### 不用 Docker

本机有 `ffmpeg` 和 Python 3.11+ 即可：

```bash
pip install numpy
MUSIC_DIRS=~/Music DATA_DIR=./data PORT=18080 python -m app.server
```

## 它怎么判断「是同一首」

三层，从严到松，任意一层命中就归为一组：

| 层 | 方法 | 能抓到的情况 |
|---|---|---|
| 1 | 文件 MD5 | 一模一样的文件（两次下载、备份副本） |
| 2 | 解码后 PCM 的 MD5 | 音频流完全相同，只是标签/封面/容器被改过 |
| 3 | 色度声学指纹 | 同一录音的不同压制：320k mp3 / 128k mp3 / flac / m4a / opus，音量被改、被 EQ 过、被响度归一化 |

第 3 层：ffmpeg 解码 → 去掉开头静音 → 单声道 11025Hz → 每 4096 点做一次 FFT（帧移 1024，约 10.8 帧/秒）→ 把 80–2000Hz 的能量折叠成 12 个半音类（色度）→ 每帧生成 24 bit 子指纹。比对时在 ±40 帧（约 ±3.7 秒）内滑动对齐，取最小误码率（BER）。

### 相似率怎么算的

24 bit 随机比对的期望 BER 是 **0.5**，所以「毫无关系」的基准是 50% 而不是 0。直接显示 `1-BER` 会把不相干的歌也标成 60%，看着吓人。所以页面上的相似率是：

```
相似率 = max(0, 1 - 2 × BER)
```

实测（合成样本）：

| 情况 | BER | 页面显示 |
|---|---|---|
| 同一个文件 / 只改了标签 | 0.00% | 100% |
| 320k mp3 vs flac | 0.13% | 100% |
| 128k mp3 vs flac | 1.6% | 97% |
| aac 192k 且音量减到 40% | 3.2% | 94% |
| opus 96k | 5.5% | 89% |
| 被 EQ 过（切掉 200Hz 以下、6k 以上） | 6.4% | 87% |
| **不同的歌** | **约 40%** | **约 20%** |

默认阈值卡在 56%，落在 87% 和 20% 之间的大空档里，所以对参数不敏感。页面上的滑块可以随时调 —— 配对结果按更宽的上限存着，**调阈值不需要重新扫描**。

## 大库怎么撑住的

两两全比对是不现实的：2 万首就是 2 亿对，按每对 0.12ms 算要跑 6.5 小时。所以配对是分级流水线，一级比一级贵，绝大多数配对在最便宜的那一级就被淘汰了：

1. **时长窗口** —— 按时长排序，只看邻近的（默认差 6 秒以内）
2. **色度相关** —— 12 维向量，整个窗口一次矩阵乘算完
3. **短指纹预筛** —— 只用开头几百帧，对整批候选批量 XOR + popcount。滑动范围跟「对齐搜索范围」设置保持一致（默认 ±40）—— 预筛要是搜得比完整比对窄，偏移大的重复在这一级就被判成不相干了，那个设置也就成了假开关
4. **完整比对** —— 只有活到这一步的才从库里读完整指纹

完整指纹留在 SQLite 里（2 万首约 200MB），只有第 4 级才按需读；常驻内存的只有预筛矩阵（2 万首 26MB）。

实测（合成指纹，M 系列 Mac）：

| 曲库规模 | 配对耗时 | 完整验证的配对数 | 占全量的比例 |
|---|---|---|---|
| 2,000 | 0.4 秒 | 120 | 0.006% |
| 5,000 | 1.6 秒 | 300 | 0.002% |
| 20,000 | 21 秒 | 1,200 | 0.0006% |
| 20,000（关掉色度预筛的最坏情况） | 149 秒 | 1,200 | 0.0006% |

召回率 100%，误报 0。合成数据的色度向量比真实音乐更容易区分，所以真实曲库应该落在 21 秒和 149 秒之间。

> 上表是预筛固定 ±12 帧时测的。现在预筛跟着「对齐搜索范围」走（默认 ±40），代价是配对阶段大约慢 3.5 倍 —— 同一组合成数据实测 2 万首 15.5 秒 → 55.1 秒。嫌慢就把这个参数调回 12，代价是开头差一段的版本抓不到。

**扫描本身**（ffmpeg 解码 + 指纹提取）才是大头：每首 4 分钟的歌约 0.2 秒 CPU 时间，8 并行的话 2 万首约 8 分钟。第二次扫只处理新增和改动过的文件，秒回。

## 页面能干什么

- **扫描前选择文件夹** —— 支持多目录，并记住上次选择。飞牛原生版从系统目录选择器选择并授权；Docker / 本机版可浏览部署方配置的 `MUSIC_DIRS` 及其子目录。扫描只处理本次所选范围，未改动且分析参数一致的文件继续使用缓存。旧版索引首次升级时需为所选范围重新分析一次。
- **重复分组** —— 每组按「无损 > 高码率 > 大文件」推荐一个保留项，其余标出相似率。可以试听（支持拖进度条）后再决定。**结果是边扫边出的**，不用等整轮跑完
- **分组排序** —— 默认按最新发现排序，扫描中新发现的重复或新增成员的分组排在前面，方便边扫边处理；也可切换为「按可回收容量」。排序选择会保存在当前浏览器；重扫确认已有配对不会改变其发现时间。升级前的结果没有发现时间，排在新增结果后面。
- **全部歌曲** —— 分页 + 搜索（文件名/标题/歌手/专辑）+ 排序
- **回收站** —— 删除默认是移入 `/data/trash`，随时可恢复。恢复不需要重新扫描（指纹是软删除，留在库里的）。也可以选「永久删除」直接从磁盘删掉，不进回收站
- **停止** —— 扫描和比对随时能中断，正在跑的 ffmpeg 会被直接杀掉，不用等这一轮跑完
- **批量删除** —— 一次选几千首也不会把接口拖超时：提交后接口立刻返回，后台慢慢删，页面上显示进度。恢复和清空回收站同理

分组页和歌曲列表都分页，封面抽出来会缓存到 `data/covers/`（没有内嵌封面的也记下来，不会反复白跑 ffmpeg）。
- **设置** —— 所有算法参数都能在这里调，见下节

![设置界面](docs/img/settings.png)

底部工具条会显示已选中的数量和体积。如果某一组被**整组**选中（连保留项一起），会明确警告 —— 那意味着这首歌一个副本都不剩。

### 结果是边扫边出的

大库第一次扫要跑一两个小时，全程盯着空白页面是不合理的，所以结果分两批冒出来：

| 阶段 | 这时能看到什么 |
|---|---|
| 分析中 | **完全相同的文件**（第 1、2 层，靠哈希认出来，不需要两两比对）已经开始成组显示 |
| 比对中 | 不同压制的重复陆续加入，进度条会显示「已找到 N 对」 |
| 完成 | 全部结果 |

页面上会有一条「扫描进行中，下面的结果还会继续增加」的提示，扫完自动消失。

**重扫时旧结果不会先消失**。配对按轮次写入，新一轮确认过的直接更新，没被确认的等这轮结束才清理 ——
所以不会出现「点了重扫，列表突然空了，等十分钟才慢慢回来」。

## 参数调整

所有算法参数都在页面的**「设置」**里，按「改了要付出什么代价」分四档，页面上直接标出来：

| 档位 | 参数 | 代价 |
|---|---|---|
| 立即生效 | 相似率下限 | 重新分组即可，不用重扫 |
| 需要重新配对 | 配对存储上限、时长容差（比例 / 秒下限）、对齐搜索范围、色度预筛下限 | 只重跑比对，不重新解码文件。2 万首几十秒到几分钟 |
| 需要全量重扫 | 每首分析时长、跳过短于 | 改的是指纹本身，已有指纹全部作废 |
| 下次扫描时生效 | 并行解码数 | 只影响扫描过程 |

改完点保存，页面会按档位问你要不要立刻重新配对 / 重扫。**改指纹参数后即使你只点「开始扫描」，后端也会自己识别出指纹已作废并强制全量重来** —— 不会让你拿着新参数看旧结果。

参数表定义在 [`app/settings.py`](app/settings.py) 里，前端照着渲染表单，加参数不用动前端。命令行也共用同一份设置：

```bash
python -m app.cli --data ./data settings                        # 看当前值
python -m app.cli --data ./data settings --set max_offset=120 --set dur_tolerance=0.3
```

### 只能由部署方决定的（环境变量）

这些部署设置不在页面上修改。`MUSIC_DIRS` 决定 Docker / 本机版可访问的范围，扫描时可在此范围内选择子目录；飞牛原生版使用系统授予的目录权限。

| 变量 | 默认 | 说明 |
|---|---|---|
| `MUSIC_DIRS` | `/music` | 允许选择的音乐根目录，多个用 `:` 分隔 |
| `DATA_DIR` | `/data` | 索引库、回收站、封面缓存 |
| `PORT` / `HOST` | `8080` / `0.0.0.0` | 监听地址 |
| `AUTH_TOKEN` | 空 | 设了之后所有 API 都要带 token |
| `SCAN_ON_START` | `0` | 启动时自动扫一次 |

`THRESHOLD` / `SCAN_JOBS` / `ANALYZE_SECONDS` 也能用环境变量给初值，但只在库里还没存过设置时生效 —— 之后以页面上改的为准。

**权限**：容器默认以 root 跑，删除挂载进来的文件没问题，但新建的回收站文件属主会是 root。想让属主跟你一致，在 compose 里加 `user: "1000:1000"`（换成 `id -u`/`id -g` 的输出）。

**安全**：没有账号体系，删除接口是裸的。只在内网用；要暴露出去就设 `AUTH_TOKEN`，或者放在带认证的反向代理后面。

设了 `AUTH_TOKEN` 之后，第一次用 `http://地址:18080/?token=你的串` 打开，令牌会存进浏览器的 localStorage 并从地址栏抹掉，之后直接访问即可。试听和封面走查询串传令牌（`<audio>` 标签没法带自定义请求头）。

## 升级和数据持久化

**索引不在镜像里，也不在容器里** —— 它在你挂载的 `/data` 目录中。所以下面这些操作**都不会丢数据**：

```bash
docker compose pull && docker compose up -d --build   # 重建镜像 + 重建容器
docker compose down && docker compose up -d           # 停掉再起
docker rm -f music-dedupe && docker rmi 镜像ID          # 连容器带镜像一起删
```

升级完重新扫描也是增量的，实测「本轮分析 0 个文件」—— 不用重扫几万首。

`docker compose down -v` 里的 `-v` 只删 Docker 管理的具名卷；本项目用的是 bind mount（宿主机目录），**删不掉**。实测验证过。

### 什么情况下才会丢

| 操作 | 后果 |
|---|---|
| 删掉宿主机上的 `data/` 目录 | 索引和回收站都没了，要重扫 |
| 改 `DATA_DIR` 或改挂载路径 | 相当于换了个新库 |
| **忘记挂载 `/data`** | 索引写进容器内部，容器一重建就没了 |
| 在页面上「清空回收站」 | 回收站里的文件真正删除，不可恢复 |
| 在页面上点「永久删除」 | 直接从磁盘删掉，不进回收站，不可恢复 |

最后一种最隐蔽，所以容器**启动时会明确警告**：

```
====================================================================
  警告：/data 没有挂载到宿主机。
  索引和回收站会随容器一起消失 —— 重建容器时前功尽弃。
  请加上挂载，例如：  -v ./data:/data
====================================================================
```

> Dockerfile 里刻意**没有**写 `VOLUME`。有 `VOLUME` 的话 Docker 会在你忘记挂载时偷偷建一个匿名卷，
> 容器重建就换成新卷，索引静默消失还留一地孤儿卷 —— 宁可明确报警，也不要这种"贴心"兜底。

### 备份

值钱的只有一个文件：

```bash
cp data/index.db data/index.db.bak      # 停掉容器再拷，或者用 sqlite3 .backup
```

丢了也不是灾难，重扫一遍就有了 —— 只是几万首要跑一两个小时。回收站里还没确认删除的文件在 `data/trash/`，那个丢了才真没了。`data/covers/` 只是封面缓存，删了会自动重建。

## 命令行

不开页面也能用，适合放进 cron：

```bash
python -m app.cli --data ./data scan ~/Music        # 扫描并出报告
python -m app.cli --data ./data report --threshold 0.22
python -m app.cli --data ./data settings            # 查看/修改参数
```

`scan` 的参数选项不传就沿用库里已存的设置（也就是页面上调过的那份），传了就写回去，两边不会打架。

命令行只出报告，不删文件 —— 删除是需要人眼确认的事，放在页面上做。

## 已知边界

- **只分析每首歌的前 4 分钟**。前 4 分钟相同、后面不同的两个版本会被判为重复。
- **时长差超过 6 秒的默认不比**。同一首歌的剪辑版 vs 完整版抓不到 —— 把设置里的「时长容差」和「对齐搜索范围」调大能抓到，代价是配对明显变慢。
- **变速/变调的版本抓不到**。色度指纹对音高偏移敏感，加速播放的版本会被当成不同的歌。
- **Live 版 / 翻唱 / 重录本来就是不同的录音**，不会也不该被判为重复。
- 推荐保留项在几个文件规格完全一样时按路径长度决定，可能不是你想留的那个 —— 页面上自己勾就是了。

## 开发

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest          # 98 个测试，会真的用 ffmpeg 合成音频跑完整流程
ruff check .
```

细节见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 目录结构

```
app/
├── engine.py        指纹提取 + 分级配对（numpy）
├── settings.py      可调参数的定义与持久化
├── store.py         SQLite 索引
├── scanner.py       扫描调度 + 分组
├── server.py        HTTP API + 音频流
├── cli.py           命令行入口
└── static/index.html  单文件前端，无构建步骤
docs/
└── fnos.md          飞牛 fnOS 部署指南
docker-compose.yml       本机 / 通用
docker-compose.fnos.yml  飞牛专用（路径、权限、资源限制都预设好了）
build-amd64.sh           ARM 机器上交叉构建 x86 镜像并导出 tar
tests/            98 个测试，含真实音频的端到端用例
legacy/
└── music-dedupe.mjs  最早的 Node 版 CLI，功能同第 1-3 层，留作参考
```

Python 侧只依赖 numpy，前端无需构建；飞牛目录选择使用随包提供的官方 Web SDK。

## 许可

[MIT](LICENSE)。

Docker 镜像里打包了 Alpine 的 ffmpeg 二进制（LGPL/GPL），分发镜像时需一并遵守其许可，
详见 [NOTICE](NOTICE)。只用源码自己装 ffmpeg 的话不受此影响。
