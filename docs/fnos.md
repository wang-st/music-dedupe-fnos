# 部署到飞牛 fnOS

本页介绍 Docker 部署。面向 fnOS 1.2.1011 的原生应用源码及 x86_64 / ARM64 打包准备见 [原生应用说明](../fnos/README.md)。Docker 部署整体分四步：**确认音乐路径 → 传代码 → 构建启动 → 扫描**。

> 下面的界面路径按 fnOS 的常见布局写，你的版本菜单名可能略有出入，但命令行部分是通用的。

---

## 0. 先解决架构问题

**镜像架构要与目标 NAS 一致**。Mac（Apple Silicon）默认构建 arm64 镜像，不能直接搬到 J4125 等 x86_64 设备；ARM64 飞牛则需要 arm64 镜像。

两个办法，选一个：

- **在飞牛上构建**（推荐）。简单，不用管架构，本文按这个走。
- **在 Mac 上交叉构建再导过去**。飞牛上不方便构建（比如没法访问 pypi）时用，见文末。

---

## 1. 开 SSH，找到音乐目录

在飞牛的 **设置 → 系统 → 终端/SSH** 里打开 SSH，然后：

```bash
ssh 你的用户名@飞牛的IP
```

飞牛的存储空间挂在 `/vol1`、`/vol2`……共享文件夹就是 `/vol1/<共享文件夹名>`。先看看有哪些：

```bash
ls /vol1
```

找到音乐所在的那个，确认一下里面确实是音乐文件：

```bash
ls /vol1/音乐 | head
```

顺便记下你的 uid 和 gid，后面要用：

```bash
id
```

一般是 `uid=1000(你的用户名) gid=1000(...)`。

> 如果你在用飞牛自带的音乐/影音应用，它的媒体库指向的就是某个共享文件夹，挂那个目录即可。

---

## 2. 把代码传上去

在你的 Mac 上：

```bash
scp -r ~/Desktop/music-dedupe 你的用户名@飞牛的IP:/vol1/docker/
```

（`/vol1/docker/` 不存在就先 `mkdir -p /vol1/docker`，或者换成任意你有权限的目录。）

---

## 3. 改配置

SSH 回飞牛上：

```bash
cd /vol1/docker/music-dedupe
vi docker-compose.fnos.yml
```

要改的就三处：

| 位置 | 改成 |
|---|---|
| `- /vol1/音乐:/music` | 你第 1 步找到的真实路径 |
| `user: "1000:1000"` | 你 `id` 命令的输出 |
| `SCAN_JOBS: "4"` | 你的物理核心数（`nproc` 查看） |

**强烈建议同时把 `AUTH_TOKEN` 打开**。这个服务能删你的音乐文件，而飞牛很可能开着外网访问：

```bash
openssl rand -hex 16     # 把输出填进 AUTH_TOKEN
```

设了之后，访问页面要在地址后面带上 `?token=你的串`，比如 `http://飞牛IP:8080/?token=abc123...`。

---

## 4. 构建并启动

```bash
docker compose -f docker-compose.fnos.yml up -d --build
```

第一次要下基础镜像加装依赖，几分钟。看日志确认起来了：

```bash
docker compose -f docker-compose.fnos.yml logs -f
```

出现下面这样就成了：

```
music-dedupe 已启动 → http://0.0.0.0:8080
  音乐目录: ['/music']
  数据目录: /data
```

浏览器打开 `http://飞牛的IP:8080`，点右上角「开始扫描」。

---

## 5. 关于扫描速度

NAS 的 CPU 比笔记本弱不少，而且音乐一般放在机械盘上，**瓶颈往往是读盘而不是算力**。

一个粗略的量级：

| 曲库 | 大致耗时（4 核 N100 级 CPU + 机械盘） |
|---|---|
| 2,000 首 | 10 分钟上下 |
| 10,000 首 | 半小时到 1 小时 |
| 20,000 首 | 1–2 小时 |

几点：

- **第一次慢，之后很快**。第二次扫只处理新增和改动过的文件，几万首也是秒回。
- 扫描过程中页面可以正常用，进度条实时更新，随时能点「停止」。
- 嫌它占资源，把 compose 里的 `cpus: "3.0"` 调小；想快就把 `cpus` 和 `mem_limit` 两行注释掉，再把 `SCAN_JOBS` 调到核心数。
- 想让它半夜自己扫，见下面的定时扫描。

---

## 6. 定时扫描（可选）

飞牛的 **计划任务** 里加一条，或者直接用 crontab：

```bash
crontab -e
```

```
# 每天凌晨 3 点增量扫一次
0 3 * * * docker exec music-dedupe python -m app.cli --data /data scan /music >> /vol1/docker/music-dedupe/scan.log 2>&1
```

命令行只扫描和出报告，**不会删任何文件** —— 删除永远要你在页面上手动确认。

---

## 7. 删完之后

- 删除默认是移到 `/data/trash`（也就是宿主机的 `/vol1/docker/music-dedupe/data/trash`），**随时能在页面「回收站」里恢复**，恢复不需要重新扫描。
- 确认没删错之后，在回收站点「清空回收站」才是真正释放空间。
- 底部还有一个「永久删除」，那是直接从磁盘删掉、不进回收站的，删之前想清楚。
- 一次选几千首也没问题：接口提交完就返回，后台慢慢删，进度显示在页面顶部。
- 如果你在用飞牛的音乐应用，删完记得去那边**重新扫描媒体库**，否则它的索引里还留着已经不存在的曲目。

---

## 8. 升级时会丢数据吗

不会。索引在你挂载的 `./data` 里，不在镜像或容器里。改了代码想升级：

```bash
cd /vol1/docker/music-dedupe
git pull                                              # 或者重新 scp 一份
docker compose -f docker-compose.fnos.yml up -d --build
```

容器和镜像都会重建，索引、设置、回收站原封不动，重扫也是增量的（本轮分析 0 个文件）。

**唯一要小心的是别改挂载路径**。`./data:/data` 里左边那个是相对 compose 文件所在目录的，
所以别把项目目录挪来挪去；真要挪就写绝对路径，比如 `/vol1/docker/music-dedupe/data:/data`。

万一忘了挂 `/data`，容器启动日志里会有一大段警告，`docker compose logs` 一眼能看到。

要备份就拷 `data/index.db` 一个文件。丢了不是灾难，重扫就有了，只是几万首要跑一两个小时。

---

## 常见问题

**页面打不开**

```bash
docker compose -f docker-compose.fnos.yml ps        # 看容器在不在
docker compose -f docker-compose.fnos.yml logs      # 看有没有报错
```

端口被占的话，把 compose 里的 `"8080:8080"` 改成 `"18080:8080"`，访问 `:18080`。

**日志里说音乐目录不存在**

挂载路径写错了。回到第 1 步用 `ls /vol1` 确认，注意中文目录名要写全，路径里有空格要加引号。

**扫描完一首歌都没有**

进容器里看看它到底看到了什么：

```bash
docker exec music-dedupe ls /music
```

空的就是挂载路径不对。

**能看到歌但删不掉**

权限问题。确认 compose 里的 `user:` 跟 `id` 的输出一致，且音乐目录挂载**没有加 `:ro`**。实在不行先去掉 `user:` 那行用 root 跑（代价是回收站里的文件属主会变成 root）。

**改完 compose 怎么生效**

```bash
docker compose -f docker-compose.fnos.yml up -d
```

改的是 `环境变量` 会重建容器，`/data` 里的索引不受影响，不用重扫。

---

## 附：在 Mac 上交叉构建再导过去

飞牛上不方便构建时用这个。在 Mac 项目目录下：

```bash
./build-amd64.sh
```

会生成 `music-dedupe-amd64.tar`（约 90MB）。传过去并加载：

```bash
scp music-dedupe-amd64.tar 你的用户名@飞牛IP:/vol1/docker/
ssh 你的用户名@飞牛IP
docker load -i /vol1/docker/music-dedupe-amd64.tar
```

然后把 `docker-compose.fnos.yml` 里的 `build: .` 那行删掉（保留 `image: music-dedupe:local`），再 `docker compose -f docker-compose.fnos.yml up -d`。

> 顺带一提：**别把 Mac 上跑出来的 `data/` 目录直接搬到飞牛**。两个架构的浮点舍入有极微小差异，指纹不是逐位相同的（实测相似率差约 1%，不影响判定，但没必要混着用）。直接在飞牛上重新扫一次就好。
