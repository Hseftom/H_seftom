# H_seftom

一个命令行视频下载器。自动识别视频来源，走对应平台的最快路径；不认识的站点自己嗅探，实在不行用内置 yt-dlp 兜底。

**下载完就是标准 MP4（H.264 + AAC）**：不需要装 ffmpeg，不需要额外播放器，Windows / macOS / 手机双击就能播。

## 支持范围

| 来源 | 方式 | 说明 |
|---|---|---|
| 央视频 | playvinfo + cKey 签名 | 直取 CDN 源文件 |
| 微信公众号 | 解析文章内嵌视频信息 | 自动选最高清晰度 |
| 哔哩哔哩 | 登录态检测 + DASH/durl | 已登录直接 1080P+/4K；未登录可选扫码或 720P |
| 快手 | 移动端分享页 | 优先无水印高清档 |
| 抖音 | 无头浏览器访客态 | 抓不到自动弹浏览器手动模式，可登录也可不登录 |
| 其他站点 | 页面静态解析 → 浏览器抓包 → HLS 分段下载 | 支持 AES-128 加密，TS/fMP4 自动转标准 MP4 |
| 全部 | 内置 yt-dlp 兜底 | 上面都失败时自动再试一次 |

## 快速开始

**① 一条命令安装**（推荐）

```bash
pip install h-seftom            # PyPI 正式包
pip install "h-seftom[ytdlp]"   # 同时装上 yt-dlp 通道
```

安装后命令为 `h-seftom "链接或分享文案"`。国内如果 PyPI 慢，用下面任一条：

```bash
# 走镜像取 main 分支（始终最新，不用翻墙也不用装 git）
pip install "https://ghproxy.net/https://github.com/Hseftom/H_seftom/archive/refs/heads/main.zip"

# 或从 Gitee 取 wheel 再本地安装（Gitee 会拦 pip 默认 UA，所以先 curl）
curl -LO https://gitee.com/hseftom/H_seftom/releases/download/v2.4.3/h_seftom-2.4.3-py3-none-any.whl
pip install ./h_seftom-2.4.3-py3-none-any.whl
```

**② 单文件版，解压即用**（yt-dlp 已打包在内，只需本机有 Python 3.9+）

| 渠道 | 下载地址 |
|---|---|
| Gitee（国内直连） | https://gitee.com/hseftom/H_seftom/releases/download/v2.4.3/H_seftom-2.4.3.zip |
| GitHub（海外） | https://github.com/Hseftom/H_seftom/releases/download/v2.4.3/H_seftom-2.4.3.zip |

```bash
python H_seftom.pyz "链接或分享文案"
```

**③ 源码运行**（clone 后，yt-dlp 用 pip 装的那份）

```bash
pip install yt-dlp
python H_seftom.py "链接"
```

脚本本身也可直接取用（CDN 直链，改完即生效）：

- https://cdn.jsdelivr.net/gh/Hseftom/H_seftom@main/H_seftom.py
- https://raw.githack.com/Hseftom/H_seftom/main/H_seftom.py

仓库地址：[GitHub](https://github.com/Hseftom/H_seftom) ｜ [Gitee 镜像](https://gitee.com/hseftom/H_seftom) ｜ [PyPI](https://pypi.org/project/h-seftom/)

想把 yt-dlp 打进去做成单文件，运行：

```bash
python make_pyz.py     # 生成 H_seftom.pyz
```

把整段分享文案直接丢进去也行，程序会自己找出链接：

```bash
h-seftom "7.88 复制打开抖音… https://v.douyin.com/xxxx/"
```

## 参数

| 参数 | 作用 |
|---|---|
| `-o, --out 目录` | 保存目录，默认桌面 |
| `-d, --detect` | 只判定来源并打印，不下载 |
| `--as 平台` | 强制指定平台：yangshipin / weixin / bilibili / kuaishou / douyin / generic / ytdlp |
| `-f, --force` | 覆盖同名文件（默认自动改名保留旧的） |
| `--bili-login` | 扫码登录 B站，SESSDATA 存本地（之后自动 1080P+/4K） |
| `--bili-logout` | 删除本地保存的 B站登录信息 |
| `--play` | 下载完用系统默认播放器打开 |
| `--yt-dlp` | 跳过本地解析，直接走 yt-dlp |
| `--no-fallback` | 关闭自动兜底 |
| `-V` | 版本号 |

支持一次传多个链接，会逐个下载并汇总成功/失败数量。

## 运行依赖

- **playwright**：抖音和通用嗅探需要，复用系统已装的 Edge/Chrome，不用额外下载浏览器内核
- **pycryptodome**：央视频签名与 m3u8 解密
- **qrcode**（可选）：`--bili-login` 在终端里画二维码；没装也能登录，会打印链接让你在浏览器里打开再扫
- **ffmpeg**（完全可选）：装了会用 ffmpeg 转封装，快一点；**不装也一律输出 MP4**，内置纯 Python 转封装负责 TS→MP4、fMP4→MP4、DASH 音视频合并
- **yt-dlp**：单文件版已内置；从源码运行需 `pip install yt-dlp`，或用 `make_pyz.py` 自行打包

```bash
pip install playwright pycryptodome yt-dlp
```

## 常见问题

**B站只有 720P？** 程序会先检测登录态：

- 已登录：直接按 1080P+/4K 请求（DASH 音视频分别下载，本地合并成 MP4，不需要 ffmpeg）
- 未登录：给你两个选项 —— `1` 扫码登录后下 1080P+，`2` 不登录直接下 720P

登录只需一次：

```bash
h-seftom --bili-login
```

扫码后 SESSDATA 存在 `~/.h_seftom.json`，之后不用再管；也可以用环境变量 `BILI_SESSDATA` 覆盖。

**下载出来是什么格式？** 一律 `.mp4`（H.264 + AAC，`moov` 在文件头，边下边播/拖进度条都正常）。不装 ffmpeg、不装任何播放器工具，Windows 自带播放器、手机相册、浏览器都能直接打开。

**抖音报找不到浏览器？** 程序会依次尝试 Edge / Chrome 的注册通道、常见安装路径、Playwright 自带 Chromium。都没有时会明确告诉你装 Edge/Chrome，或执行 `playwright install chromium`。如果无头抓取失败，会自动弹出有头浏览器：你可以登录，也可以不登录，页面能正常播放就会自动下载 720P。

**下载失败时看到两段错误？** 表示本程序和 yt-dlp 都没成功，现在分行显示：

```
ERROR: 两条通道都没成功
  本程序：…
  yt-dlp：…
```

## 开发与测试

```bash
python -m pytest tests -q        # 105 passed / 1 skipped
```

覆盖范围：CLI 与参数、来源判定与 ID 解析、TS→MP4（含 faststart 校验）、HLS 的 AES-128 / `EXT-X-BYTERANGE` / fMP4+`EXT-X-MAP` / `EXT-X-MEDIA` 独立音轨、DASH 音视频轨合并、抖音清晰度选择、央视频短链解析。

离线用例的素材由 PyAV 现场编码或本地生成，不下载大文件；只有“真实短链解析”一条需要网络。

## 免责声明

本项目仅供个人学习与技术研究使用，请勿用于批量抓取、二次分发或任何侵犯版权的内容。使用者需自行承担因使用本工具产生的一切法律责任，作者不对任何滥用行为负责。下载他人作品前请确认你拥有相应权利或已获得授权。

## 第三方组件

- [yt-dlp](https://github.com/yt-dlp/yt-dlp) — Unlicense，单文件发行版中已内置，源码仓库通过依赖安装
