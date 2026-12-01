# 参与开发

## 本地跑起来

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
MUSIC_DIRS=~/Music DATA_DIR=./data HOST=127.0.0.1 PORT=8080 python -m app.server
```

需要系统里有 `ffmpeg` 和 `ffprobe`（`brew install ffmpeg` / `apt install ffmpeg`）。

## 测试

```bash
pytest              # 全部
pytest -k engine    # 只跑指纹相关
ruff check .        # lint
```

测试会**真的用 ffmpeg 合成音频再走完整流程**，不是 mock。指纹算法的正确性没法靠 mock 验证 ——
mp3 和 flac 解出来的采样值本来就不一样，这正是要测的地方。

目录切换的前端回归测试通过 Node.js 标准库执行实际页面脚本，替换 DOM、网络和计时器边界。已安装 Node.js 时会随 `pytest` 自动执行，未安装时仅跳过这一项，无需安装 npm 依赖或构建页面。

其中这两条是项目的立身之本，改动指纹相关代码后务必确认它们还过：

- `test_same_recording_different_encoding_matches` —— 同一录音的不同压制必须判为相同
- `test_different_songs_do_not_match` —— 不同的歌必须远离阈值

## 加一个可调参数

往 `app/settings.py` 的 `SCHEMA` 里加一项就行，前端会自动渲染出对应的滑块，命令行也会自动多一个选项。
关键是选对 `scope`，它决定了改这个参数要付出多大代价：

| scope | 含义 |
|---|---|
| `query` | 改完立刻生效，只是换个过滤条件 |
| `match` | 要重跑配对（不重新解码文件） |
| `analyze` | 改的是指纹本身，必须全量重新分析 |
| `scan` | 只影响扫描过程 |

标成 `analyze` 的参数会自动进入指纹签名，用户改了之后即使只点「开始扫描」，后端也会强制全量重来。

## 代码风格

- 注释写「为什么」，不写「做了什么」—— 代码本身已经说了做什么
- 不引入新的运行时依赖。Python 侧只有 numpy，前端无需构建；飞牛目录选择所需的官方 Web SDK 原样随包提供
- 面向 NAS 部署，内存和 CPU 都不宽裕，别假设机器很强

## 提 PR 之前

CI 会运行 Ruff、三个 Python 版本的测试和代码密钥扫描。本地至少确认 `ruff check .` 和 `pytest` 通过。
