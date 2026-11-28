# -*- coding: utf-8 -*-
"""
H_seftom.py —— 五平台统一视频下载器（单文件程序）

支持：央视频 / 微信公众号 / 哔哩哔哩 / 快手 / 抖音，以及任意未知站点的通用嗅探。

用法：
    python H_seftom.py "<链接或分享文字>"                  # 下载到桌面
    python H_seftom.py "<链接1>" "<链接2>" ...             # 批量
    python H_seftom.py "<链接>" -o "D:/视频"               # 指定目录
    python H_seftom.py "<链接>" --detect                   # 只判定来源，不下载
    python H_seftom.py "<链接>" --as bilibili              # 强制指定平台
    python H_seftom.py "<链接>" --force                    # 覆盖同名文件
    python H_seftom.py -h                                  # 完整帮助

结构（三层，职责清晰）：
    1. 判定层 detect_source()：域名 → 作品 ID → 文案关键词，三级判定，
       返回 (平台, 判定依据, 规范化链接)，不做任何网络试错。
    2. 分派层 HANDLERS 字典：判定后直接查表调用对应处理器，不逐个尝试。
    3. 平台层：每个处理器只负责「拿到最高清晰度直链 + 生成文件名」，
       下载、进度、重试、ftyp 校验、失败清理由统一函数 download() 承担。

平台要点：
    央视频  playvinfo 接口 + cKey 8.1 签名（AES-128-CBC），直取 CDN mp4。
    公众号  解析文章 HTML 里的 mp_video_trans_info，取 mpvideo.qpic.cn 直链，
            按 height 选最高清晰度；旧的 /mp/videoplayer 匿名接口已失效。
    B站     先查 nav 判断登录态：已登录直接按 4K/1080P+ 请求；未登录会问
            1) 扫码登录 2) 不登录（720P）。playurl 用 fnval=1（durl 单文件
            muxed），免 ffmpeg；支持 b23.tv 短链、BV/av 号、多 P。
    快手    移动端分享页 v.m.chenzhongtech.com/fw/photo/{id} 内嵌无水印直链，
            优先 hd 高清档；接口版会触发验证码，所以只抓 HTML。
    抖音    无头 Edge 打开视频页，截获 aweme/detail 响应；抓不到就自动弹出
            有头浏览器，用户可登录也可不登录，页面播出来即下载 720P。
    通用    未知站点自己嗅探：
            ① 静态解析页面（<video>/<source>/og:video/JSON-LD/JS 里的媒体直链）
            ② 解析不到就用无头 Edge 打开页面，拦截网络响应里的 video/*、m3u8
            ③ 拿到 m3u8 就自己下分片（支持 AES-128 解密、master 选最高码率）并拼接

兜底策略：任何平台在本程序失败后，会自动改用 yt-dlp 再试一次（前提是本机装了
yt-dlp）；两边都失败才报错。加 --no-fallback 可关闭，加 --yt-dlp 可直接走 yt-dlp。

依赖：pycryptodome（央视频签名 + HLS 解密）、playwright（抖音 / 通用嗅探，复用系统 Edge）。
yt-dlp 既作为独立通道（--as ytdlp），也作为任何失败后的自动兜底。单文件发行版
H_seftom.pyz 内已打包 yt-dlp；源码运行时会优先用同目录 vendor/yt_dlp，没有就用
pip 装的那份。
HLS 一律输出 MP4：有 ffmpeg 用 ffmpeg 转，没有就用内置的纯 Python 转封装
（解 TS 的 PAT/PMT/PES → 重写 avcC/esds → 标准 MP4），不再留 .ts。
"""

from __future__ import annotations

import argparse
import json
import mmap
import os
import re
import shutil
import ssl
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

__version__ = "2.4.3"


def _prog_name() -> str:
    """显示用的程序名：随调用方式变化（python H_seftom.py / .pyz / pip 装好的 h-seftom）。"""
    name = os.path.basename(sys.argv[0] or "").strip()
    for ext in (".exe", ".pyz", ".py", ".PY", ".EXE", ".PYZ"):
        if name.endswith(ext):
            name = name[: -len(ext)]
            break
    return name or "H_seftom"


PROG = _prog_name()

# 内置 yt-dlp：优先用随程序携带的 vendor/yt_dlp（源码运行时生效；
# 打包成 .pyz 后 yt_dlp 就在压缩包根目录，import 直接命中）。
_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.join(_HERE, "vendor"), _HERE):
    if os.path.isdir(os.path.join(_p, "yt_dlp")) and _p not in sys.path:
        sys.path.insert(0, _p)

# 本机桌面被 OneDrive 重定向到这里
OUT_DIR = r"D:\Downloads\OneDrive\Desktop"

UA_DESKTOP = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
UA_MOBILE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 "
             "Safari/604.1")
UA_WX = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36 MicroMessenger/7.0.20")


class DownloadError(Exception):
    """可预期的失败（用于给出干净的提示，不打印堆栈）。"""


# ============================ 通用工具 ============================
def fmt_size(n: int) -> str:
    if n >= 1 << 30:
        return f"{n / (1 << 30):.2f} GB"
    return f"{n / (1 << 20):.1f} MB"


def sanitize(name: str, limit: int = 100) -> str:
    """清理成合法文件名，并限制长度（避免 Windows 长路径）。"""
    name = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", (name or "").strip())
    name = re.sub(r"\s+", " ", name).strip().strip(".").strip()
    if len(name) > limit:
        name = name[:limit].rstrip()
    return name or "video"


def unique_path(path: str) -> str:
    """同名文件存在时追加 (2)(3)…，不覆盖已有文件。"""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    i = 2
    while os.path.exists(f"{stem} ({i}){ext}"):
        i += 1
    return f"{stem} ({i}){ext}"


def _urlopen(url: str, headers: dict | None = None, timeout: int = 30, verify: bool = True):
    req = urllib.request.Request(url, headers=headers or {})
    if verify:
        return urllib.request.urlopen(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout,
                                  context=ssl._create_unverified_context())


def _is_cert_error(e: Exception) -> bool:
    return isinstance(getattr(e, "reason", e), ssl.SSLError)


def http_get(url: str, headers: dict | None = None, timeout: int = 30, retries: int = 2):
    """带轻量重试的 GET（返回 response 对象）。

    少部分站点证书链不完整，遇到证书错误时降级为不校验再试一次
    （只影响取页面/取直链，最终文件仍有 ftyp 校验）。
    """
    last = None
    verify = True
    for attempt in range(retries + 1):
        try:
            return _urlopen(url, headers, timeout, verify)
        except Exception as e:  # noqa: BLE001
            last = e
            if verify and _is_cert_error(e):
                verify = False
                continue
            if attempt < retries:
                time.sleep(1.0 + attempt)
    raise DownloadError(f"网络请求失败：{last}")


def http_json(url: str, headers: dict | None = None, timeout: int = 30):
    raw = http_get(url, headers, timeout).read().decode("utf-8", "ignore")
    try:
        return json.loads(raw.strip().strip("()"))
    except json.JSONDecodeError:
        raise DownloadError(f"接口返回非 JSON：{raw[:200]}")


def follow_redirect(url: str, headers: dict | None = None) -> str:
    try:
        return http_get(url, headers, timeout=20).geturl()
    except Exception:  # noqa: BLE001
        return url


# ============================ 统一下载 ============================
def download(url: str, out_path: str, headers: dict | None = None,
             force: bool = False, retries: int = 3, timeout: int = 60,
             check_mp4: bool = True, quiet: bool = False) -> str:
    """流式下载 + 进度 + 重试 + ftyp 校验。返回最终文件路径。"""
    if os.path.exists(out_path) and os.path.getsize(out_path) > 0 and not force:
        if not quiet:
            print(f"SKIP: 已存在 {out_path}（{fmt_size(os.path.getsize(out_path))}，--force 可覆盖）")
        return out_path
    out_path = unique_path(out_path) if not force else out_path
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    last_err = None
    verify = True
    attempt = 0
    while attempt < retries:
        attempt += 1
        try:
            with _urlopen(url, headers, timeout, verify) as r, open(out_path, "wb") as f:
                total = int(r.headers.get("Content-Length") or 0)
                done, t0 = 0, time.time()
                while True:
                    chunk = r.read(1 << 22)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    spd = done / max(time.time() - t0, 0.001) / (1 << 20)
                    if total:
                        pct = min(done * 100 // total, 100)
                        print(f"\r  {pct:3d}%  {fmt_size(done)} / {fmt_size(total)}  "
                              f"{spd:5.1f} MB/s", end="", flush=True)
                    else:
                        print(f"\r  {fmt_size(done)}  {spd:5.1f} MB/s", end="", flush=True)
            print()

            size = os.path.getsize(out_path)
            with open(out_path, "rb") as f:
                head = f.read(16)
            if size == 0:
                raise DownloadError("下载内容为空")
            if check_mp4 and b"ftyp" not in head and not out_path.lower().endswith(".m3u8"):
                raise DownloadError(f"文件头异常 {head[:8]!r}，可能不是可播放 MP4")
            if not quiet:
                print(f"OK: {out_path} ({fmt_size(size)})")
            return out_path
        except Exception as e:  # noqa: BLE001
            last_err = e
            try:
                if os.path.exists(out_path):
                    os.remove(out_path)
            except OSError:
                pass
            if verify and _is_cert_error(e):  # 证书问题：不校验重试，不计入失败次数
                verify = False
                attempt -= 1
                continue
            if attempt < retries:
                print(f"\n  [!] 第 {attempt} 次失败（{e}），重试…")
                time.sleep(1.5 * attempt)
    raise DownloadError(f"下载失败：{last_err}")


# ============================ 央视频 ============================
YSP_API = "https://playvv.yangshipin.cn/playvinfo"


def _pick_yangshipin_vid(text: str) -> str | None:
    """从 URL / JSON / HTML 里提取央视频 vid。"""
    if not text:
        return None
    m = (re.search(r"[?&]vid=([a-z0-9]+)", text, re.I)
         or re.search(r'"vid"\s*:\s*"([a-z0-9]+)"', text, re.I)
         or re.search(r"""vid\s*=\s*["']([a-z0-9]+)""", text, re.I)
         or re.search(r"vid%3D([a-z0-9]+)", text, re.I))
    return m.group(1) if m else None


def _yangshipin_vid_via_browser(url: str) -> str | None:
    """落地页纯 JS 渲染时，用无头浏览器从网络请求 / 页面内容里捞 vid。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None

    found: list[str] = []

    def on_request(req):
        v = _pick_yangshipin_vid(req.url)
        if v and v not in found:
            found.append(v)

    with sync_playwright() as p:
        try:
            browser = _launch_browser(p, headless=True)
        except DownloadError:
            return None
        try:
            ctx = browser.new_context(locale="zh-CN", user_agent=UA_DESKTOP)
            page = ctx.new_page()
            page.on("request", on_request)
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
            except Exception:  # noqa: BLE001
                pass
            deadline = time.time() + 12
            while time.time() < deadline and not found:
                try:
                    v = _pick_yangshipin_vid(page.content())
                    if v:
                        found.append(v)
                        break
                    page.wait_for_timeout(600)
                except Exception:  # noqa: BLE001
                    break
        finally:
            browser.close()
    return found[0] if found else None


def _yangshipin_vid(url: str) -> str:
    """从链接里取 vid：URL → 短链重定向后的 URL → 落地页 HTML → 无头浏览器。"""
    vid = _pick_yangshipin_vid(url)
    if vid:
        return vid

    final = url
    try:
        final = follow_redirect(url, {"User-Agent": UA_DESKTOP})
    except Exception:  # noqa: BLE001
        pass
    vid = _pick_yangshipin_vid(final)
    if vid:
        return vid

    try:
        html = http_get(final, {"User-Agent": UA_DESKTOP}).read().decode("utf-8", "ignore")
    except Exception as e:  # noqa: BLE001
        raise DownloadError(f"打开央视频页面失败：{type(e).__name__}") from e
    vid = _pick_yangshipin_vid(html) or _pick_yangshipin_vid(urllib.parse.unquote(html))
    if vid:
        return vid

    vid = _yangshipin_vid_via_browser(final)
    if vid:
        return vid
    raise DownloadError("无法从链接解析 video id（短链可能已失效，或落地页需要浏览器渲染）")


def yangshipin(url: str, out_dir: str, force: bool = False) -> str:
    try:
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import pad
    except ImportError:
        raise DownloadError("需要 pycryptodome：pip install pycryptodome")

    vid = _yangshipin_vid(url)
    guid = uuid.uuid4().hex

    def ckey(rnd: str) -> str:
        tr = (f"|{vid}|{rnd}|mg3c3b04ba|1.3.5|{guid}|4330701|"
              "https://m.yangshipin.cn/|mozilla/5.0 (iphone; cpu||Mozilla|Netscape|iPhone|")
        pr = 0
        for ch in tr:
            pr = ((pr << 5) - pr + ord(ch)) & 0xFFFFFFFF
        if pr >= 0x80000000:
            pr -= 0x100000000
        key = bytes.fromhex("4e2918885fd98109869d14e0231a0bf4")
        iv = bytes.fromhex("16b17e519ddd0ce5b79d7a63a4dd801c")
        enc = AES.new(key, AES.MODE_CBC, iv).encrypt(pad(f"|{pr}{tr}".encode(), 16, style="pkcs7"))
        return "--01" + enc.hex().upper()

    hdr = {"User-Agent": UA_MOBILE, "Referer": "https://m.yangshipin.cn/", "Accept": "*/*"}
    probe = http_json(f"{YSP_API}?{urllib.parse.urlencode({'vid': vid, 'platform': '4330701', 'otype': 'json'})}", hdr)
    cur = str(probe.get("curTime") or int(time.time()))

    params = {
        "charge": "0", "defaultfmt": "auto", "otype": "json", "guid": guid,
        "flowid": f"{guid}_4330701", "platform": "4330701", "sdtfrom": "v7007",
        "defnpayver": "1", "appVer": "1.3.5", "host": "m.yangshipin.cn",
        "ehost": f"https://m.yangshipin.cn/portrait_video?vid={vid}",
        "refer": "m.yangshipin.cn", "sphttps": "1", "sphls": "1",
        "_rnd": cur, "spwm": "4", "vid": vid, "defn": "fhd",
        "encryptVer": "8.1", "cKey": ckey(cur),
    }
    data = http_json(f"{YSP_API}?{urllib.parse.urlencode(params)}", hdr)

    vi = (data.get("vl", {}).get("vi") or [None])[0]
    if not vi:
        raise DownloadError(f"未取到视频信息：{json.dumps(data, ensure_ascii=False)[:200]}")
    ui = vi.get("ul", {}).get("ui", [])
    base = ui[0].get("url", "") if ui else ""
    fn, vkey = vi.get("fn"), vi.get("fvkey")
    if not (base and fn and vkey):
        raise DownloadError("直链字段缺失（fn / fvkey / url）")

    title = vi.get("ti") or vid
    vurl = f"{base}{fn}?vkey={vkey}&platform=2"
    ext = ".m3u8" if fn.lower().endswith(".m3u8") else ".mp4"
    print(f"  标题: {title}")
    print(f"  清晰度: {vi.get('defn') or 'fhd'}")
    return download(vurl, os.path.join(out_dir, sanitize(title) + ext),
                    {"User-Agent": UA_MOBILE, "Referer": "https://m.yangshipin.cn/"}, force)


# ============================ 微信公众号 ============================
def weixin(url: str, out_dir: str, force: bool = False) -> str:
    html = http_get(url, {"User-Agent": UA_MOBILE}).read().decode("utf-8", "ignore")

    title = ""
    for pat in (r'property="og:title" content="([^"]+)"', r"var msg_title = '(.*?)'"):
        m = re.search(pat, html)
        if m:
            title = m.group(1).strip()
            break

    infos = re.findall(
        r"format_id: '(\d+)' \* 1 \|\| 0,.*?height: '(\d+)'.*?"
        r"url: \('(http://mpvideo\.qpic\.cn/[^']+)'\)", html, re.S)
    if not infos:
        raise DownloadError("文章里没找到视频（可能无视频、需登录或已被删除）")

    fmt_id, height, vurl = max(infos, key=lambda x: int(x[1]))
    vurl = vurl.replace("\\x26amp;", "&").replace("http://", "https://", 1)
    if not title:
        title = "微信视频"
    print(f"  标题: {title}")
    print(f"  清晰度: {height}p (format {fmt_id})")
    return download(vurl, os.path.join(out_dir, sanitize(title) + ".mp4"),
                    {"User-Agent": UA_WX, "Referer": "https://mp.weixin.qq.com/"}, force)


# ============================ 哔哩哔哩 ============================
BILI_UA = UA_DESKTOP
BILI_BV_RE = r"(BV[0-9A-Za-z]{10})"


def bilibili_id(text: str) -> str | None:
    m = re.search(BILI_BV_RE, text)
    if m:
        return m.group(1)
    m = re.search(r"\bav(\d+)", text, re.I)
    if m:
        return "av" + m.group(1)
    m = re.search(r"https?://b23\.tv/[\w\-]+", text)
    if m:
        final = follow_redirect(m.group(0), {"User-Agent": BILI_UA})
        mm = re.search(BILI_BV_RE, final) or re.search(r"/video/av(\d+)", final) \
            or re.search(r"\bav(\d+)", final, re.I)
        if mm:
            g = mm.group(1)
            return g if g.lower().startswith("bv") else "av" + g
    return None


# ---- B站登录态：环境变量优先，其次本地配置文件（--bili-login 写入） ----
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".h_seftom.json")


def load_config() -> dict:
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f) or {}
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except OSError as e:
        print(f"  [!] 保存配置失败：{e}")


def bili_sessdata() -> str:
    """SESSDATA：环境变量 BILI_SESSDATA > 配置文件。"""
    return (os.environ.get("BILI_SESSDATA", "").strip()
            or str(load_config().get("bili_sessdata") or "").strip())


def bili_nav(sessdata: str) -> dict:
    """用 SESSDATA 查 nav 接口，确认是否真的登录（isLogin / uname / vipStatus）。"""
    hdrs = {"User-Agent": BILI_UA, "Referer": "https://www.bilibili.com/"}
    if sessdata:
        hdrs["Cookie"] = f"SESSDATA={sessdata}"
    try:
        return (http_json("https://api.bilibili.com/x/web-interface/nav", hdrs, timeout=20)
                .get("data") or {})
    except Exception:  # noqa: BLE001
        return {}


def bili_login(wait: int = 180) -> int:
    """扫码登录 B站，把 SESSDATA 存到 ~/.h_seftom.json。返回 0 表示成功。"""
    hdrs = {"User-Agent": BILI_UA, "Referer": "https://www.bilibili.com/"}
    try:
        j = http_json("https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
                      hdrs, timeout=20)
    except Exception as e:  # noqa: BLE001
        print(f"ERROR: 获取登录二维码失败：{e}")
        return 1
    d = j.get("data") or {}
    qr_url, key = d.get("url"), d.get("qrcode_key")
    if not qr_url or not key:
        print(f"ERROR: 接口返回异常：{j}")
        return 1

    try:
        import qrcode
        qr = qrcode.QRCode(border=1)
        qr.add_data(qr_url)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
        print("请用「哔哩哔哩」App 扫上方二维码（或用下面链接在浏览器里打开再扫）")
    except ImportError:
        print("未安装 qrcode，终端画不了二维码。请在浏览器打开下面链接，用 B站 App 扫码：")
    print(f"  {qr_url}")

    deadline = time.time() + max(wait, 30)
    last = None
    while time.time() < deadline:
        time.sleep(1.5)
        try:
            r = http_get("https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
                         f"?qrcode_key={key}&source=main-fe-header", hdrs, timeout=20)
            body = json.loads(r.read().decode("utf-8", "ignore"))
        except Exception:  # noqa: BLE001
            continue
        data = body.get("data") or {}
        code = data.get("code")
        if code == 0:
            sess = ""
            q = urllib.parse.parse_qs(urllib.parse.urlparse(data.get("url") or "").query)
            if q.get("SESSDATA"):
                sess = q["SESSDATA"][0]
            if not sess:
                for sc in r.headers.get_all("Set-Cookie") or []:
                    m = re.search(r"SESSDATA=([^;]+)", sc)
                    if m:
                        sess = m.group(1)
                        break
            if not sess:
                print("ERROR: 登录成功但没取到 SESSDATA，请重试")
                return 1
            cfg = load_config()
            cfg["bili_sessdata"] = sess
            cfg["bili_saved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            save_config(cfg)
            print(f"OK: 登录成功，SESSDATA 已保存到 {CONFIG_PATH}")
            print("    以后下载自动 1080P+，不用再设环境变量。")
            return 0
        if code == 86038:
            print("ERROR: 二维码已过期，请重新运行 --bili-login")
            return 1
        if code == 86090 and last != code:
            print("  已扫码，请在手机上点「确认登录」…")
        elif code == 86101 and last != code:
            print("  等待扫码…")
        last = code
    print("ERROR: 等待超时，未完成登录")
    return 1
def _bili_dash(key: str, cid, title: str, hdrs: dict, out_dir: str,
               force: bool, qn: int = 120) -> str:
    """登录后的高清通道：DASH 分别取视频/音频，本地合并成 MP4（不依赖 ffmpeg）。"""
    pd = http_json(f"https://api.bilibili.com/x/player/playurl?{key}&cid={cid}"
                   f"&qn={qn}&fnval=16&fourk=1", hdrs).get("data") or {}
    dash = pd.get("dash") or {}
    vids = [v for v in (dash.get("video") or []) if v.get("baseUrl") or v.get("base_url")]
    auds = [a for a in (dash.get("audio") or []) if a.get("baseUrl") or a.get("base_url")]
    if not vids:
        raise DownloadError("DASH 没有返回视频流")

    # 优先 H.264（codecid=7），兼容性最好；同编码取画质/码率最高的
    h264 = [v for v in vids if v.get("codecid") == 7]
    best = max(h264 or vids, key=lambda v: (v.get("id") or 0, v.get("bandwidth") or 0))
    besta = (max(auds, key=lambda a: (a.get("id") or 0, a.get("bandwidth") or 0))
             if auds else None)
    print(f"  清晰度: {best.get('width') or '?'}x{best.get('height') or '?'}"
          f"  DASH 音视频分离，下载后本机合并")
    if best.get("codecid") not in (7, None):
        print("  [!] 该清晰度只有 HEVC/AV1 编码，个别老播放器可能打不开")

    tmp = tempfile.mkdtemp(prefix="bili_")
    try:
        def grab(part, name):
            urls = [part.get("baseUrl") or part.get("base_url")]
            urls += list(part.get("backupUrl") or part.get("backup_url") or [])
            last = None
            for u in [x for x in urls if x]:
                try:
                    return download(u, os.path.join(tmp, name), hdrs, force=True,
                                    check_mp4=False, quiet=True)
                except DownloadError as e:  # 备用线路
                    last = e
            raise DownloadError(f"{name} 下载失败：{last}")

        vp = grab(best, "video.m4s")
        ap = grab(besta, "audio.m4s") if besta else None
        out = os.path.join(out_dir, sanitize(title) + ".mp4")
        if not force:
            out = unique_path(out)
        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
        _merge_mp4_tracks(vp, ap, out)
        print(f"OK: {out} ({fmt_size(os.path.getsize(out))})")
        return out
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def bilibili(url: str, out_dir: str, force: bool = False) -> str:
    bid = bilibili_id(url)
    if not bid:
        raise DownloadError("无法解析 B站视频 ID（BV 号 / av 号 / b23.tv 短链）")

    pm = re.search(r"[?&]p=(\d+)", url)
    page_no = int(pm.group(1)) if pm else 1

    hdrs = {"User-Agent": BILI_UA, "Referer": "https://www.bilibili.com/"}
    sessdata = bili_sessdata()
    nav: dict = {}
    if sessdata:
        nav = bili_nav(sessdata)
        if not nav.get("isLogin"):
            print("  [!] 本地 B站登录态已失效，需要重新登录")
            sessdata = ""

    if not sessdata:
        print("  登录检测: 未登录（匿名最高 720P）")
        choice = ""
        if sys.stdin.isatty():
            print("  请选择：")
            print("    1) 扫码登录，下载 1080P 或更高")
            print("    2) 不登录，直接下载 720P")
            try:
                choice = input("  输入 1 或 2（默认 2）: ").strip()
            except (EOFError, KeyboardInterrupt):
                choice = "2"
        if choice == "1":
            if bili_login() == 0:
                sessdata = bili_sessdata()
                nav = bili_nav(sessdata) if sessdata else {}
            if not sessdata or not nav.get("isLogin"):
                print("  登录未完成，本次仍按匿名 720P 下载")
                sessdata = ""
        else:
            if sys.stdin.isatty():
                print("  → 使用匿名 720P（想升级随时运行 --bili-login）")
    else:
        who = nav.get("uname") or "已登录账号"
        print(f"  登录检测: 已登录（{who}），按最高清晰度请求")

    if sessdata:
        hdrs["Cookie"] = f"SESSDATA={sessdata}"

    key = f"bvid={bid}" if bid.startswith("BV") else f"aid={bid[2:]}"
    v = http_json(f"https://api.bilibili.com/x/web-interface/view?{key}", hdrs)
    if v.get("code") != 0:
        raise DownloadError(f"获取视频信息失败：code={v.get('code')} {v.get('message')}")

    vd = v["data"]
    title = vd.get("title") or bid
    pages = vd.get("pages") or [{"cid": vd.get("cid"), "part": ""}]
    if not 1 <= page_no <= len(pages):
        page_no = 1
    page = pages[page_no - 1]
    cid = page.get("cid") or vd.get("cid")
    if len(pages) > 1:
        title = f"{title}_P{page_no}"
        if page.get("part"):
            title += f"_{page['part']}"

    # 已登录：优先 DASH 拿 1080P+/4K，本地合并成 MP4（不用 ffmpeg）
    if sessdata:
        print(f"  标题: {title}")
        try:
            return _bili_dash(key, cid, title, hdrs, out_dir, force)
        except DownloadError as e:
            print(f"  [!] 高清通道未成功：{e}")
            print("  → 退回单文件 MP4 通道")

    # 未登录（或 DASH 失败）：fnval=1 → durl 单文件，匿名 720P
    qn = 120 if sessdata else 64
    pd = http_json(f"https://api.bilibili.com/x/player/playurl?{key}&cid={cid}"
                   f"&qn={qn}&fnval=1&fourk=1", hdrs).get("data") or {}
    durl = pd.get("durl") or []
    if not durl:
        hint = "" if sessdata else "（番剧/付费内容需登录：运行 --bili-login）"
        raise DownloadError(f"未取到视频流{hint}")

    accept = pd.get("accept_description") or []
    quality = pd.get("quality")
    # durl 对 4K 支持不稳定：若 qn=120 反而降级，退回 1080P+ 再要一次
    if sessdata and (quality or 0) < 112:
        pd2 = http_json(f"https://api.bilibili.com/x/player/playurl?{key}&cid={cid}"
                        "&qn=112&fnval=1&fourk=1", hdrs).get("data") or {}
        if (pd2.get("quality") or 0) > (quality or 0) and pd2.get("durl"):
            pd, durl = pd2, pd2["durl"]
            accept = pd.get("accept_description") or []
            quality = pd2.get("quality")
    qmap = dict(zip(pd.get("accept_quality") or [], accept))
    qname = qmap.get(quality) or (accept[0] if accept else f"qn{quality}")

    print(f"  标题: {title}")
    print(f"  清晰度: {qname} | 分段: {len(durl)}")
    out = os.path.join(out_dir, sanitize(title) + ".mp4")

    if len(durl) == 1:
        return download(durl[0]["url"], out, hdrs, force)

    # 极少见的多段：逐段下载后按序拼接
    out = unique_path(out) if not force else out
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    parts, size = [], 0
    try:
        for i, seg in enumerate(durl):
            tp = f"{out}.part{i}"
            download(seg["url"], tp, hdrs, force=True)
            parts.append(tp)
        with open(out, "wb") as fo:
            for tp in parts:
                with open(tp, "rb") as fi:
                    while True:
                        c = fi.read(1 << 22)
                        if not c:
                            break
                        fo.write(c)
                        size += len(c)
    finally:
        for tp in parts:
            try:
                os.remove(tp)
            except OSError:
                pass
    with open(out, "rb") as f:
        head = f.read(16)
    if b"ftyp" not in head:
        raise DownloadError("分段拼接后文件头异常")
    print(f"OK: {out} ({fmt_size(size)})")
    return out


# ============================ 快手 ============================
KS_ID_RE = r"(?:short-video/|fw/photo/|photoId=)([0-9A-Za-z]{15,40})"


def kuaishou_id(text: str) -> str | None:
    m = re.search(KS_ID_RE, text)
    if m:
        return m.group(1)
    m = re.search(r"https?://(?:v\.kuaishou\.com|www\.kuaishou\.com/f)/[\w\-]+/?", text)
    if not m:
        return None
    final = follow_redirect(m.group(0), {"User-Agent": UA_MOBILE})
    m = re.search(KS_ID_RE, final)
    return m.group(1) if m else None


def kuaishou(url: str, out_dir: str, force: bool = False) -> str:
    pid = kuaishou_id(url)
    if not pid:
        raise DownloadError("无法解析快手视频 ID（photoId / v.kuaishou.com 短链）")

    share = f"https://v.m.chenzhongtech.com/fw/photo/{pid}"
    html = http_get(share, {"User-Agent": UA_MOBILE}).read().decode("utf-8", "ignore")

    title = pid
    m = re.search(r'"caption"\s*:\s*"([^"]{2,200})"', html)
    if m:
        title = m.group(1)

    urls = re.findall(r'https?://[^"\'\s<>]+?\.mp4[^"\'\s<>]*', html)
    if not urls:
        raise DownloadError("页面内没有 mp4 直链（可能是图文/直播/触发验证）")

    seen, hd, normal = set(), [], []
    for u in urls:
        if u in seen:
            continue
        seen.add(u)
        (hd if ("photo-video-mz" in u or "_hd" in u or "hd15" in u) else normal).append(u)
    vurl = hd[0] if hd else normal[0]

    print(f"  标题: {title}")
    print(f"  清晰度: {'高清' if hd else '基础'}")
    return download(vurl, os.path.join(out_dir, sanitize(title) + ".mp4"),
                    {"User-Agent": UA_MOBILE, "Referer": "https://v.m.chenzhongtech.com/"}, force)


# ============================ 抖音 ============================
DOUYIN_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
DOUYIN_ID_RE = r"(?:video/|note/|modal_id=)(\d{15,})"


def douyin_id(text: str) -> str | None:
    m = re.search(DOUYIN_ID_RE, text) or re.fullmatch(r"\s*(\d{15,})\s*", text)
    if m:
        return m.group(1)
    m = re.search(r"https?://v\.douyin\.com/[\w\-]+/?", text)
    if not m:
        return None
    final = follow_redirect(m.group(0), {"User-Agent": DOUYIN_UA})
    m = re.search(DOUYIN_ID_RE, final)
    return m.group(1) if m else None


def _douyin_pick_best(detail: dict) -> tuple[str | None, str, str]:
    """优先取最高码率的 H.264 直链（跳过 bytevc1/2），没有再退回 play_addr / download_addr。

    参考 yt-dlp 的 _parse_aweme_video_app：bit_rate 列表本身就是清晰度候选，
    按 bit_rate 降序遍历，第一个可用直链即为最高清晰度，因此必须排在
    play_addr（通常是 720P、可能带水印的默认流）之前，否则恒回退到低清。
    """
    v = detail.get("video", {}) or {}
    desc = (detail.get("desc") or "").strip()
    author = (detail.get("author") or {}).get("nickname", "")

    cand: list[str] = []

    # ① 码率从高到低，取第一个非 bytevc 的 H.264 直链
    for br in sorted((v.get("bit_rate") or []), key=lambda x: -(x.get("bit_rate") or 0)):
        bpa = br.get("play_addr") or {}
        url_key = (bpa.get("url_key") or "").lower()
        # bytevc1/2 是字节自研 h265/vvc，普通播放器打不开；字段名各版本不一，全部兼容
        is_bytevc = ("bytevc" in url_key or "h265" in url_key or "hevc" in url_key
                     or bool(br.get("is_bytevc1")) or bool(br.get("is_h265")))
        if bpa.get("url_list") and not is_bytevc:
            cand.append(bpa["url_list"][0])

    # ② 兜底：默认播放流 / 下载流（仅在 bit_rate 全部不可用时才会被选中）
    for name in ("play_addr", "download_addr"):
        addr = v.get(name) or {}
        if addr.get("url_list"):
            cand.append(addr["url_list"][0])

    # 去重，避免兜底链接与已选中的码率链接重复
    seen: set[str] = set()
    uniq: list[str] = []
    for u in cand:
        if u and u not in seen:
            seen.add(u)
            uniq.append(u)
    return (uniq[0] if uniq else None), desc, author


def _browser_paths() -> list[str]:
    """系统里常见浏览器路径（channel 启动失败时按路径再试）。"""
    if os.name == "nt":
        roots = [os.environ.get("PROGRAMFILES(X86)", r"C://Program Files (x86)"),
                 os.environ.get("PROGRAMFILES", r"C://Program Files"),
                 os.environ.get("LOCALAPPDATA", "")]
        rels = [r"Microsoft\Edge\Application\msedge.exe",
                r"Google\Chrome\Application\chrome.exe",
                r"Chromium\Application\chrome.exe"]
        return [os.path.join(r, x) for r in roots if r for x in rels]
    if sys.platform == "darwin":
        return ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    return ["/usr/bin/microsoft-edge", "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable", "/usr/bin/chromium", "/usr/bin/chromium-browser"]


def _launch_browser(p, headless: bool = True):
    """依次尝试 Edge / Chrome 的 channel、安装路径、Playwright 自带 chromium。"""
    args = ["--mute-audio", "--autoplay-policy=no-user-gesture-required"]
    tried = []
    for ch in ("msedge", "chrome"):
        try:
            return p.chromium.launch(channel=ch, headless=headless, args=args)
        except Exception as e:  # noqa: BLE001
            tried.append(f"{ch}({type(e).__name__})")
    for exe in _browser_paths():
        if not os.path.exists(exe):
            continue
        try:
            return p.chromium.launch(executable_path=exe, headless=headless, args=args)
        except Exception as e:  # noqa: BLE001
            tried.append(f"{os.path.basename(exe)}({type(e).__name__})")
    try:
        return p.chromium.launch(headless=headless, args=args)
    except Exception as e:  # noqa: BLE001
        tried.append(f"chromium({type(e).__name__})")
    raise DownloadError(
        "找不到可用浏览器（已尝试 " + "、".join(tried) + "）。"
        "请安装 Microsoft Edge 或 Chrome，或执行：playwright install chromium")


def _douyin_run(aid: str, out_dir: str, force: bool, headless: bool,
                wait_s: int, guide: bool = False) -> str:
    """打开抖音视频页抓 detail 响应并下载。headless=False 时用户可自行登录。"""
    from playwright.sync_api import sync_playwright

    found: dict = {}
    media: list[str] = []

    def on_response(resp):
        try:
            u = resp.url
            if "aweme/v1/web/aweme/detail" in u:
                j = resp.json()
                if j.get("aweme_detail"):
                    found["d"] = j["aweme_detail"]
            elif "douyinvod" in u and u not in media:
                media.append(u)
        except Exception:  # noqa: BLE001
            pass

    with sync_playwright() as p:
        browser = _launch_browser(p, headless=headless)
        ctx = browser.new_context(locale="zh-CN", user_agent=DOUYIN_UA)
        try:
            page = ctx.new_page()
            page.on("response", on_response)
            try:
                page.goto(f"https://www.douyin.com/video/{aid}",
                          wait_until="domcontentloaded", timeout=60000)
            except Exception as e:  # noqa: BLE001
                raise DownloadError(f"打开视频页失败：{type(e).__name__}")
            if guide:
                print("  浏览器已打开：可以登录（扫码/短信），也可以不登录。")
                print(f"  页面上能正常播放就会自动抓取，最多等 {wait_s} 秒；关掉窗口可提前结束。")
            deadline = time.time() + wait_s
            while time.time() < deadline:
                if found.get("d") or media:
                    break
                try:
                    if page.is_closed():
                        break
                    page.wait_for_timeout(700)
                except Exception:  # noqa: BLE001
                    break

            detail = found.get("d")
            if detail:
                vurl, desc, author = _douyin_pick_best(detail)
                print(f"  标题: {desc[:60] or aid}")
                if author:
                    print(f"  作者: {author}")
            else:
                vurl, desc = (media[0] if media else None), aid
            if not vurl:
                raise DownloadError("没抓到视频地址（可能需要在页面里点一下播放，或该作品是图文）")

            out = os.path.join(out_dir, sanitize(desc or aid) + ".mp4")
            if not force:
                out = unique_path(out)
            os.makedirs(os.path.dirname(out) or ".", exist_ok=True)

            print("  下载中…")
            try:
                resp = ctx.request.get(vurl, headers={"Referer": "https://www.douyin.com/"},
                                       timeout=180000)
                body = resp.body()
            except Exception as e:  # noqa: BLE001
                raise DownloadError(f"直链下载失败：{type(e).__name__}")
            with open(out, "wb") as f:
                f.write(body)
            with open(out, "rb") as f:
                head = f.read(16)
            bad = None
            if not body:
                bad = "下载内容为空"
            elif b"ftyp" not in head:
                bad = f"文件头异常 {head[:8]!r}，可能不是可播放 MP4"
            if bad:
                try:
                    os.remove(out)
                except OSError:
                    pass
                raise DownloadError(bad)
            print(f"OK: {out} ({fmt_size(len(body))})")
            return out
        finally:
            browser.close()


def douyin(url: str, out_dir: str, force: bool = False) -> str:
    try:
        import playwright  # noqa: F401
    except ImportError:
        raise DownloadError("需要 playwright：pip install playwright（复用系统 Edge，无需 install chromium）")

    aid = douyin_id(url)
    if not aid:
        raise DownloadError("无法解析抖音作品 ID")

    try:
        return _douyin_run(aid, out_dir, force, headless=True, wait_s=30)
    except Exception as e:  # noqa: BLE001
        msg = str(e) if isinstance(e, DownloadError) else f"{type(e).__name__}: {e}"
        print(f"  [!] 自动抓取没成功：{msg}")
        try:
            wait = int(os.environ.get("H_SEFTOM_DOUYIN_WAIT", "180") or 180)
        except ValueError:
            wait = 180
        print(f"  → 改用浏览器手动模式：可登录，也可不登录；最多等 {wait} 秒")
        try:
            return _douyin_run(aid, out_dir, force, headless=False, wait_s=wait, guide=True)
        except Exception as e2:  # noqa: BLE001
            msg2 = str(e2) if isinstance(e2, DownloadError) else f"{type(e2).__name__}: {e2}"
            raise DownloadError(f"无头模式：{msg}；浏览器手动模式：{msg2}")


# ============================ 通用嗅探（未知站点，不求外援） ============================
MEDIA_EXT_RE = re.compile(
    r"https?://[^\s\"'<>\\]+?\.(?:mp4|m3u8|flv|webm|mov)(?:\?[^\s\"'<>\\]*)?", re.I)
HLS_EXT = (".m3u8",)

OG_VIDEO_RE = re.compile(
    r"<meta[^>]+(?:property|name)=[\"']og:video(?::(?:url|secure_url))?[\"'][^>]*>", re.I)
MEDIA_ATTR_PATTERNS = (
    r'<(?:video|source|audio)[^>]*?\ssrc\s*=\s*["\']([^"\']+)["\']',
    r'"contentUrl"\s*:\s*"([^"]+)"',
    r'"(?:playUrl|videoUrl|video_url|play_url|file)"\s*:\s*"([^"\\]*'
    r'\.(?:mp4|m3u8)[^"\\]*)"',
)


def _unescape_url(u: str) -> str:
    u = (u or "").strip().strip("\"'")
    u = (u.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")
         .replace("&amp;", "&").replace("\\x26amp;", "&").replace("&#38;", "&"))
    if u.startswith("//"):
        u = "https:" + u
    return u


def _is_media_url(u: str) -> bool:
    return bool(MEDIA_EXT_RE.fullmatch(u.split("#")[0]))


def _page_title(html: str) -> str:
    for pat in (r'property=["\']og:title["\'][^>]*content=["\']([^"\']+)',
                r"<title[^>]*>(.*?)</title>"):
        m = re.search(pat, html, re.I | re.S)
        if m:
            t = re.sub(r"\s+", " ", m.group(1)).strip()
            if t:
                return t
    return ""


def _collect_candidates(html: str, base: str) -> list[str]:
    """从页面里收集所有可能的媒体直链（去重、补全相对路径、反转义）。"""
    raw: list[str] = []
    for tag in OG_VIDEO_RE.findall(html):
        cm = re.search(r'content=["\']([^"\']+)["\']', tag, re.I)
        if cm:
            raw.append(cm.group(1))
    for pat in MEDIA_ATTR_PATTERNS:
        raw.extend(re.findall(pat, html, re.I))
    raw.extend(MEDIA_EXT_RE.findall(html))

    out, seen = [], set()
    for c in raw:
        u = _unescape_url(c)
        if not u.lower().startswith(("http://", "https://")):
            u = urllib.parse.urljoin(base, u)
        u = u.split("#")[0]
        if not _is_media_url(u) or u in seen:
            continue
        seen.add(u)
        out.append(u)
    return out


def probe_media(url: str, headers: dict) -> tuple[str, int]:
    """探测直链是否可播：返回 (类型, 字节数)。类型 = hls / mp4 / bad。"""
    try:
        if any(e in url.lower().split("?")[0] for e in HLS_EXT):
            txt = http_get(url, headers, timeout=15).read(512).decode("utf-8", "ignore")
            return ("hls", 0) if "#EXTM3U" in txt else ("bad", 0)
        h = dict(headers, Range="bytes=0-1023")
        r = http_get(url, h, timeout=15)
        ct = (r.headers.get("Content-Type") or "").lower()
        total = 0
        m = re.search(r"/(\d+)\s*$", r.headers.get("Content-Range") or "")
        if m:
            total = int(m.group(1))
        elif r.headers.get("Content-Length"):
            total = int(r.headers["Content-Length"])
        if "video" in ct or "octet-stream" in ct or "mp4" in ct:
            return "mp4", total
        if "mpegurl" in ct or "m3u8" in ct:
            return "hls", 0
        return "bad", total
    except Exception:  # noqa: BLE001
        return "bad", 0


def _score(kind: str, url: str, size: int) -> float:
    s = size / (1 << 20)
    s += {"mp4": 1000, "hls": 900}.get(kind, 0)
    low = url.lower()
    for hd, bonus in (("1080", 300), ("2160", 350), ("720", 200), ("hd", 60)):
        if hd in low:
            s += bonus
            break
    return s


def _pick_candidate(cands: list[str], headers: dict) -> dict | None:
    """探测所有候选，按「可播 + 清晰度」评分选最优。"""
    best, best_score = None, -1.0
    for u in cands[:24]:  # 限制探测数量，避免慢
        kind, size = probe_media(u, headers)
        if kind == "bad":
            continue
        sc = _score(kind, u, size)
        if sc > best_score:
            best, best_score = {"kind": kind, "url": u, "size": size}, sc
    return best


def _browser_sniff(url: str, wait_ms: int = 9000) -> tuple[list[str], str, str]:
    """无头 Edge 打开页面，拦截网络响应里的媒体地址。返回 (候选, cookie, 标题)。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return [], "", ""

    hits: list[str] = []
    state: dict = {"title": ""}

    def on_response(resp):
        try:
            u, ct = resp.url, (resp.headers.get("content-type") or "").lower()
            path = u.lower().split("?")[0]
            if ("video/" in ct or "mpegurl" in ct
                    or path.endswith((".mp4", ".m3u8", ".flv", ".webm"))):
                if u not in hits:
                    hits.append(u)
        except Exception:  # noqa: BLE001
            pass

    with sync_playwright() as p:
        try:
            browser = _launch_browser(p, headless=True)
        except DownloadError:
            return [], "", ""
        ctx = browser.new_context(locale="zh-CN", user_agent=UA_DESKTOP)
        try:
            page = ctx.new_page()
            page.on("response", on_response)
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            # 触发自动播放 + 轻微滚动，逼出懒加载的视频源
            for _ in range(wait_ms // 1000):
                page.wait_for_timeout(1000)
                try:
                    page.evaluate(
                        "() => {document.querySelectorAll('video').forEach(v => {"
                        "v.muted = true; v.play && v.play().catch(() => {});});"
                        "window.scrollBy(0, 400);}")
                except Exception:  # noqa: BLE001
                    pass
            state["title"] = (page.title() or "").strip()
            # 有些站点直接给 <video>，但请求没走缓存，补一次
            try:
                srcs = page.evaluate(
                    "() => Array.from(document.querySelectorAll('video,source'))"
                    ".map(e => e.currentSrc || e.src).filter(Boolean)")
                hits.extend([s for s in srcs if s not in hits])
            except Exception:  # noqa: BLE001
                pass
            cookies = "; ".join(f"{c['name']}={c['value']}" for c in ctx.cookies())
        finally:
            browser.close()
    return hits, cookies, state["title"]


# ===================== HLS: TS → MP4 纯 Python 转封装 =====================
# 不依赖 ffmpeg：解 MPEG-TS（PAT/PMT/PES）→ 取 H.264/AAC → 直接写标准 MP4
# （ftyp + mdat + moov，sample table 完整，可拖动进度条）。

_MP4_MATRIX = struct.pack(">9i", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)


def _mp4_box(typ: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I", 8 + len(payload)) + typ + payload


def _mp4_full(typ: bytes, ver: int, flags: int, payload: bytes) -> bytes:
    return _mp4_box(typ, bytes([ver]) + flags.to_bytes(3, "big") + payload)


def _iter_ts_packets(fp):
    """按 188 字节切包，失步时向后找 0x47 重新对齐。"""
    buf = b""
    while True:
        chunk = fp.read(4 << 20)
        if not chunk:
            break
        buf += chunk
        off, n = 0, len(buf)
        while off + 188 <= n:
            if buf[off] != 0x47:
                nxt = buf.find(b"\x47", off + 1)
                if nxt < 0:
                    off = n
                    break
                off = nxt
                continue
            yield buf[off:off + 188]
            off += 188
        buf = buf[off:]


def _ts_pts(b: bytes) -> int:
    return (((b[0] >> 1) & 0x07) << 30) | (b[1] << 22) | (((b[2] >> 1) & 0x7F) << 15) \
        | (b[3] << 7) | ((b[4] >> 1) & 0x7F)


def _annexb_nals(data: bytes) -> list[tuple[int, bytes]]:
    """拆 Annex-B 起始码，返回 [(nal_type, nal_bytes)]。"""
    starts, i = [], 0
    while True:
        j = data.find(b"\x00\x00\x01", i)
        if j < 0:
            break
        starts.append(j + 3)
        i = j + 3
    out = []
    for k, s in enumerate(starts):
        e = starts[k + 1] - 3 if k + 1 < len(starts) else len(data)
        nal = data[s:e].rstrip(b"\x00")
        if nal:
            out.append((nal[0] & 0x1F, nal))
    return out


def _adts_frames(es: bytes):
    """从 PES 载荷里切 ADTS 帧，产出 (profile, sfi, channels, raw_aac)。"""
    i = 0
    while i + 7 <= len(es):
        if es[i] != 0xFF or (es[i + 1] & 0xF0) != 0xF0:
            i += 1
            continue
        prot_absent = es[i + 1] & 1
        profile = (es[i + 2] >> 6) & 0x3
        sfi = (es[i + 2] >> 2) & 0xF
        chan = ((es[i + 2] & 1) << 2) | ((es[i + 3] >> 6) & 0x3)
        flen = ((es[i + 3] & 0x3) << 11) | (es[i + 4] << 3) | ((es[i + 5] >> 5) & 0x7)
        hlen = 7 if prot_absent else 9
        if flen < hlen or i + flen > len(es):
            break
        yield profile, sfi, chan, es[i + hlen:i + flen]
        i += flen


def _demux_ts(path: str, tmpdir: str, require_video: bool = True):
    """解析 TS，样本边解析边落盘，返回 (tracks, info)。"""
    tracks: dict = {"video": None, "audio": None}
    pmt_pid = None
    streams: dict[int, int] = {}
    cur: dict[int, bytearray] = {}
    au = {"pts": None, "dts": None, "chunks": []}
    info: dict = {}
    vpath, apath = os.path.join(tmpdir, "v.es"), os.path.join(tmpdir, "a.es")
    vf = af = None

    def write_video():
        nonlocal vf
        nals = _annexb_nals(b"".join(au["chunks"]))
        keep, sync = [], False
        for t, nal in nals:
            if t in (7, 8):  # SPS/PPS 放进 avcC，样本里不再重复
                info.setdefault("sps" if t == 7 else "pps", nal)
                continue
            if t in (9, 12):  # AUD / filler
                continue
            keep.append(nal)
            if t == 5:
                sync = True
        if not keep:
            return
        data = b"".join(struct.pack(">I", len(n)) + n for n in keep)
        if vf is None:
            vf = open(vpath, "wb")
            tracks["video"] = {"file": vpath, "samples": [], "timescale": 90000}
        tracks["video"]["samples"].append((len(data), au["pts"], au["dts"], sync))
        vf.write(data)

    def flush(pid: int, st: int):
        nonlocal af
        buf = cur.pop(pid, None)
        if not buf or len(buf) < 9:
            return
        d = bytes(buf)
        if d[:3] != b"\x00\x00\x01":
            return
        flags, hlen = d[7], d[8]
        plen = (d[4] << 8) | d[5]
        pts = dts = None
        if flags & 0x80 and len(d) >= 14:
            pts = _ts_pts(d[9:14])
        if flags & 0x40 and len(d) >= 19:
            dts = _ts_pts(d[14:19])
        es = d[9 + hlen:6 + plen if plen else len(d)]
        if st == 0x1B:  # H.264
            if pts is not None:  # 新的一帧（大帧拆成多个 PES 时后续 PES 无 PTS）
                if au["chunks"]:
                    write_video()
                au.update(pts=pts, dts=dts if dts is not None else pts, chunks=[es])
            elif au["chunks"]:
                au["chunks"].append(es)
        elif st == 0x0F:  # AAC ADTS
            for prof, sfi, chan, raw in _adts_frames(es):
                info.setdefault("aac", (prof, sfi, chan))
                if af is None:
                    af = open(apath, "wb")
                    tracks["audio"] = {"file": apath, "sizes": [], "samples": []}
                tracks["audio"]["sizes"].append(len(raw))
                af.write(raw)

    with open(path, "rb") as fp:
        for pkt in _iter_ts_packets(fp):
            pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
            pusi = pkt[1] & 0x40
            afc = (pkt[3] >> 4) & 0x3
            off = 4
            if afc in (2, 3):
                off = 5 + pkt[4]
            if afc in (0, 2) or off >= 188:
                continue
            payload = pkt[off:]

            if pid == 0 and pusi and payload:  # PAT
                p = payload[1 + payload[0]:]
                if len(p) >= 8 and p[0] == 0x00:
                    slen = ((p[1] & 0x0F) << 8) | p[2]
                    end = min(3 + slen - 4, len(p))
                    i = 8
                    while i + 4 <= end:
                        if ((p[i] << 8) | p[i + 1]) != 0:
                            pmt_pid = ((p[i + 2] & 0x1F) << 8) | p[i + 3]
                            break
                        i += 4
                continue

            if pid == pmt_pid and pusi and payload:  # PMT
                p = payload[1 + payload[0]:]
                if len(p) >= 12 and p[0] == 0x02:
                    slen = ((p[1] & 0x0F) << 8) | p[2]
                    pil = ((p[10] & 0x0F) << 8) | p[11]
                    i, end = 12 + pil, min(3 + slen - 4, len(p))
                    while i + 5 <= end:
                        st = p[i]
                        ep = ((p[i + 1] & 0x1F) << 8) | p[i + 2]
                        esil = ((p[i + 3] & 0x0F) << 8) | p[i + 4]
                        if st in (0x1B, 0x0F):
                            streams[ep] = st
                        elif st == 0x24:
                            raise ValueError("HEVC(H.265) 暂不支持自动转封装")
                        i += 5 + esil
                continue

            st = streams.get(pid)
            if st is None:
                continue
            if pusi:
                flush(pid, st)
                cur[pid] = bytearray()
            cur.setdefault(pid, bytearray()).extend(payload)

    for pid, st in list(streams.items()):
        flush(pid, st)
    if au["chunks"]:
        write_video()
    for f in (vf, af):
        if f:
            f.close()

    v = tracks["video"]
    if require_video:
        if not v or not v["samples"]:
            raise ValueError("没有解析到 H.264 视频轨")
        if "sps" not in info or "pps" not in info:
            raise ValueError("没有解析到 SPS/PPS")
    return tracks, info


class _BitReader:
    def __init__(self, b: bytes):
        self.b, self.p = b, 0

    def u(self, n: int) -> int:
        v = 0
        for _ in range(n):
            v = (v << 1) | ((self.b[self.p >> 3] >> (7 - (self.p & 7))) & 1)
            self.p += 1
        return v

    def ue(self) -> int:
        z = 0
        while self.u(1) == 0:
            z += 1
            if z > 31:
                raise ValueError("SPS 解析失败")
        return (1 << z) - 1 + (self.u(z) if z else 0)

    def se(self) -> int:
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def _sps_dimensions(sps: bytes) -> tuple[int, int]:
    """从 SPS 里读宽高（含裁剪），失败返回 (0, 0)。"""
    try:
        b, i, out = sps[1:], 0, bytearray()
        while i < len(b):
            if i + 2 < len(b) and b[i] == 0 and b[i + 1] == 0 and b[i + 2] == 3:
                out += b[i:i + 2]
                i += 3
            else:
                out.append(b[i])
                i += 1
        br = _BitReader(bytes(out))
        profile = br.u(8)
        br.u(8)
        br.u(8)
        br.ue()
        chroma = 1
        if profile in (100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135):
            chroma = br.ue()
            if chroma == 3:
                br.u(1)
            br.ue()
            br.ue()
            br.u(1)
            if br.u(1):
                for k in range(8 if chroma != 3 else 12):
                    if br.u(1):
                        last = nxt = 8
                        for _ in range(16 if k < 6 else 64):
                            if nxt:
                                nxt = (last + br.se() + 256) % 256
                            last = nxt or last
        br.ue()
        poc = br.ue()
        if poc == 0:
            br.ue()
        elif poc == 1:
            br.u(1)
            br.se()
            br.se()
            for _ in range(br.ue()):
                br.se()
        br.ue()
        br.u(1)
        w_mbs, h_map = br.ue() + 1, br.ue() + 1
        frame_only = br.u(1)
        if not frame_only:
            br.u(1)
        br.u(1)
        cl = cr = ct = cb = 0
        if br.u(1):
            cl, cr, ct, cb = br.ue(), br.ue(), br.ue(), br.ue()
        sub_w = 1 if chroma in (0, 3) else 2
        sub_h = 2 if chroma == 1 else 1
        return (max(w_mbs * 16 - (cl + cr) * sub_w, 0),
                max((2 - frame_only) * h_map * 16 - (ct + cb) * sub_h * (2 - frame_only), 0))
    except Exception:  # noqa: BLE001
        return 0, 0


def _avcc_box(sps: bytes, pps: bytes) -> bytes:
    return _mp4_box(b"avcC", bytes([1, sps[1], sps[2], sps[3], 0xFF, 0xE1])
                    + struct.pack(">H", len(sps)) + sps
                    + b"\x01" + struct.pack(">H", len(pps)) + pps)


def _desc(tag: int, payload: bytes) -> bytes:
    n = len(payload)
    if n < 128:
        return bytes([tag, n]) + payload
    return bytes([tag, 0x80 | (n >> 7), n & 0x7F]) + payload


def _esds_box(profile: int, sfi: int, chan: int) -> bytes:
    asc = bytes([((profile + 1) << 3) | (sfi >> 1), ((sfi & 1) << 7) | (chan << 3)])
    dcd = _desc(4, bytes([0x40, 0x15]) + b"\x00\x00\x00" + b"\x00\x01\xf4\x00" * 2
                + _desc(5, asc))
    return _mp4_full(b"esds", 0, 0, _desc(3, b"\x00\x01\x00" + dcd + _desc(6, b"\x02")))


def _stts_box(durs: list[int]) -> bytes:
    ents: list[list[int]] = []
    for d in durs:
        if ents and ents[-1][1] == d:
            ents[-1][0] += 1
        else:
            ents.append([1, d])
    body = struct.pack(">I", len(ents)) + b"".join(struct.pack(">II", c, d) for c, d in ents)
    return _mp4_full(b"stts", 0, 0, body)


def _ctts_box(offs: list[int]) -> bytes:
    ents: list[list[int]] = []
    for o in offs:
        if ents and ents[-1][1] == o:
            ents[-1][0] += 1
        else:
            ents.append([1, o])
    body = struct.pack(">I", len(ents)) + b"".join(struct.pack(">Ii", c, o) for c, o in ents)
    return _mp4_full(b"ctts", 1, 0, body)


def _stbl_box(entry: bytes, sizes: list[int], durs: list[int], cts: list[int],
              sync: list[bool], chunk_off: int) -> bytes:
    n = len(sizes)
    stsd = _mp4_full(b"stsd", 0, 0, struct.pack(">I", 1) + entry)
    stsc = _mp4_full(b"stsc", 0, 0, struct.pack(">I", 1) + struct.pack(">III", 1, n, 1))
    stsz = _mp4_full(b"stsz", 0, 0, struct.pack(">II", 0, n)
                     + b"".join(struct.pack(">I", s) for s in sizes))
    stco = _mp4_full(b"stco", 0, 0, struct.pack(">I", 1) + struct.pack(">I", chunk_off))
    body = stsd + _stts_box(durs)
    if any(cts):
        body += _ctts_box(cts)
    if not all(sync):
        body += _mp4_full(b"stss", 0, 0, struct.pack(">I", sum(sync))
                          + b"".join(struct.pack(">I", i + 1) for i, s in enumerate(sync) if s))
    body += stsc + stsz + stco
    return _mp4_box(b"stbl", body)


def _trak_box(track_id: int, kind: bytes, timescale: int, duration: int, entry: bytes,
              sizes: list[int], durs: list[int], cts: list[int], sync: list[bool],
              chunk_off: int, width: int = 0, height: int = 0, volume: int = 0) -> bytes:
    dur_mv = duration * 1000 // max(timescale, 1)
    tkhd = _mp4_full(b"tkhd", 0, 3, struct.pack(">IIIII", 0, 0, track_id, 0, dur_mv)
                     + b"\x00" * 8 + struct.pack(">HHHH", 0, 0, volume, 0) + _MP4_MATRIX
                     + struct.pack(">II", width << 16, height << 16))
    mdhd = _mp4_full(b"mdhd", 0, 0, struct.pack(">IIII", 0, 0, timescale, duration)
                     + struct.pack(">HH", 0x55C4, 0))
    hdlr = _mp4_full(b"hdlr", 0, 0, struct.pack(">I", 0) + kind + b"\x00" * 12
                     + (b"VideoHandler" if kind == b"vide" else b"SoundHandler") + b"\x00")
    head = (_mp4_full(b"vmhd", 0, 1, b"\x00" * 8) if kind == b"vide"
            else _mp4_full(b"smhd", 0, 0, b"\x00" * 4))
    dinf = _mp4_box(b"dinf", _mp4_full(b"dref", 0, 0, struct.pack(">I", 1)
                                       + _mp4_full(b"url ", 0, 1, b"")))
    minf = _mp4_box(b"minf", head + dinf
                    + _stbl_box(entry, sizes, durs, cts, sync, chunk_off))
    return _mp4_box(b"trak", tkhd + _mp4_box(b"mdia", mdhd + hdlr + minf))


def _ts_audio_to_mp4(ts_path: str, mp4_path: str) -> str:
    """只有音频的 TS（独立音轨）→ M4A/MP4。"""
    tmpdir = mp4_path + ".tmpa"
    os.makedirs(tmpdir, exist_ok=True)
    try:
        tracks, info = _demux_ts(ts_path, tmpdir, require_video=False)
        a = tracks.get("audio")
        if not a or "aac" not in info or not a["sizes"]:
            raise ValueError("TS 里没有 AAC 音轨")
        prof, sfi, chan = info["aac"]
        rate = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050,
                16000, 12000, 11025, 8000, 7350][sfi]
        entry = _mp4_box(b"mp4a", b"\x00" * 6 + struct.pack(">H", 1) + b"\x00" * 8
                         + struct.pack(">HHHH", chan, 16, 0, 0)
                         + struct.pack(">I", rate << 16) + _esds_box(prof, sfi, chan))
        samples, off = [], 0
        for sz in a["sizes"]:
            samples.append((off, sz, 1024, 0, True))
            off += sz
        track = {"kind": b"soun", "timescale": rate, "duration": 1024 * len(samples),
                 "entry": entry, "width": 0, "height": 0,
                 "samples": samples, "bytes": off}
        return _write_mp4([(a["file"], track)], mp4_path)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _remux_ts_to_mp4(ts_path: str, mp4_path: str) -> str:
    """把 TS 文件转成同内容的 MP4。失败抛异常（调用方保留 .ts）。"""
    tmpdir = mp4_path + ".tmpd"
    os.makedirs(tmpdir, exist_ok=True)
    try:
        tracks, info = _demux_ts(ts_path, tmpdir)
        v = tracks["video"]
        vdts = [s[2] for s in v["samples"]]
        base = min(vdts)
        vdts = [d - base for d in vdts]
        deltas = [b - a for a, b in zip(vdts, vdts[1:]) if 0 < b - a <= 180000]
        default = Counter(deltas).most_common(1)[0][0] if deltas else 3000
        vdurs = [b - a if 0 < b - a <= 180000 else default for a, b in zip(vdts, vdts[1:])]
        vdurs.append(default)
        vcts = [s[1] - s[2] for s in v["samples"]]
        vsizes = [s[0] for s in v["samples"]]
        vsync = [s[3] for s in v["samples"]]
        w, h = _sps_dimensions(info["sps"]) if "sps" in info else (0, 0)
        ventry = _mp4_box(b"avc1", b"\x00" * 6 + struct.pack(">H", 1) + b"\x00" * 16
                          + struct.pack(">HH", w, h) + struct.pack(">II", 0x480000, 0x480000)
                          + b"\x00" * 4 + struct.pack(">H", 1) + b"\x00" * 32
                          + struct.pack(">HH", 0x18, 0xFFFF)
                          + _avcc_box(info["sps"], info["pps"]))
        vdur = sum(vdurs)

        a = tracks.get("audio")
        adur = arate = 0
        aentry = b""
        asizes: list[int] = []
        if a and a["sizes"] and "aac" in info:
            prof, sfi, chan = info["aac"]
            arate = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050,
                     16000, 12000, 11025, 8000, 7350][sfi]
            asizes = a["sizes"]
            adur = 1024 * len(asizes)
            aentry = _mp4_box(b"mp4a", b"\x00" * 6 + struct.pack(">H", 1) + b"\x00" * 8
                              + struct.pack(">HHHH", chan, 16, 0, 0)
                              + struct.pack(">I", arate << 16) + _esds_box(prof, sfi, chan))

        ftyp = _mp4_box(b"ftyp", b"isom" + struct.pack(">I", 0x200) + b"isomiso2avc1mp41")
        total = sum(vsizes) + sum(asizes)

        def build_moov(off_v: int, off_a: int) -> bytes:
            traks = [_trak_box(1, b"vide", 90000, vdur, ventry, vsizes, vdurs, vcts, vsync,
                               off_v, w, h)]
            if aentry:
                traks.append(_trak_box(2, b"soun", arate, adur, aentry, asizes,
                                       [1024] * len(asizes), [0] * len(asizes),
                                       [True] * len(asizes), off_a))
            movie_dur = max(vdur * 1000 // 90000, adur * 1000 // arate if arate else 0)
            mvhd = _mp4_full(b"mvhd", 0, 0, struct.pack(">IIII", 0, 0, 1000, movie_dur)
                             + struct.pack(">I", 0x10000) + struct.pack(">H", 0x100)
                             + b"\x00\x00" + b"\x00" * 8 + _MP4_MATRIX + b"\x00" * 24
                             + struct.pack(">I", 3))
            return _mp4_box(b"moov", mvhd + b"".join(traks))

        # faststart：moov 放到 mdat 前面（stco 偏移随之重算），双击/边下边播都更省心
        probe = build_moov(0, 0)
        v_off = len(ftyp) + len(probe) + 8
        a_off = v_off + sum(vsizes)
        moov = build_moov(v_off, a_off)
        faststart = len(moov) == len(probe)
        if not faststart:  # 理论不会发生；退回 moov 置尾
            v_off = len(ftyp) + 8
            a_off = v_off + sum(vsizes)
            moov = build_moov(v_off, a_off)

        with open(mp4_path, "wb") as out:
            out.write(ftyp)
            if faststart:
                out.write(moov)
            out.write(struct.pack(">I", 8 + total) + b"mdat")
            for t in (v, a if aentry else None):
                if not t:
                    continue
                with open(t["file"], "rb") as fi:
                    while True:
                        chunk = fi.read(1 << 22)
                        if not chunk:
                            break
                        out.write(chunk)
            if not faststart:
                out.write(moov)
        if os.path.getsize(mp4_path) <= total:
            raise ValueError("转封装结果异常")
        return mp4_path
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ===================== MP4 轨道合并（B站 DASH：视频+音频 → 单文件） =====================
def _mp4_iter(buf, start: int, end: int):
    """遍历 [start,end) 内的 box，产出 (type, payload_start, payload_end, box_start, box_end)。"""
    i = start
    while i + 8 <= end:
        size = int.from_bytes(buf[i:i + 4], "big")
        typ = bytes(buf[i + 4:i + 8])
        hdr = 8
        if size == 1:
            if i + 16 > end:
                break
            size = int.from_bytes(buf[i + 8:i + 16], "big")
            hdr = 16
        elif size == 0:
            size = end - i
        if size < hdr or i + size > end:
            break
        yield typ, i + hdr, i + size, i, i + size
        i += size


def _mp4_path(buf, start: int, end: int, names: list[bytes]):
    """按层级找 box，返回 (payload_start, payload_end)。"""
    for name in names:
        nxt = None
        for typ, ps, pe, _bs, _be in _mp4_iter(buf, start, end):
            if typ == name:
                nxt = (ps, pe)
                break
        if not nxt:
            return None
        start, end = nxt
    return start, end


def _mp4_mdhd(buf, s: int, e: int) -> tuple[int, int]:
    if buf[s] == 1:
        return (int.from_bytes(buf[s + 20:s + 24], "big"),
                int.from_bytes(buf[s + 24:s + 32], "big"))
    return (int.from_bytes(buf[s + 12:s + 16], "big"),
            int.from_bytes(buf[s + 16:s + 20], "big"))


def _mp4_stsd(buf, s: int, e: int):
    for typ, ps, pe, bs, be in _mp4_iter(buf, s + 8, e):
        w = h = 0
        if typ in (b"avc1", b"avc3", b"hvc1", b"hev1"):
            w = int.from_bytes(buf[bs + 32:bs + 34], "big")
            h = int.from_bytes(buf[bs + 34:bs + 36], "big")
        return bytes(buf[bs:be]), w, h
    raise ValueError("stsd 里没有样本描述")


def _mp4_tkhd_id(buf, s: int, e: int) -> int:
    base = s + 20 if buf[s] == 1 else s + 12
    return int.from_bytes(buf[base:base + 4], "big")


def _mp4_fragments(buf, start: int, end: int, track_id: int) -> list[dict]:
    """展开 fMP4 的 moof/traf/trun，得到 [{tfdt, samples:[(offset,size,dur,cts,key)]}]。"""
    frags = []
    for typ, ps, pe, bs, _be in _mp4_iter(buf, start, end):
        if typ != b"moof":
            continue
        for t2, ps2, pe2, _bs2, _be2 in _mp4_iter(buf, ps, pe):
            if t2 != b"traf":
                continue
            tfhd = _mp4_path(buf, ps2, pe2, [b"tfhd"])
            if not tfhd:
                continue
            tf = int.from_bytes(buf[tfhd[0] + 1:tfhd[0] + 4], "big")
            tid = int.from_bytes(buf[tfhd[0] + 4:tfhd[0] + 8], "big")
            if tid != track_id:
                continue
            q = tfhd[0] + 8
            base_off = None
            if tf & 0x01:
                base_off = int.from_bytes(buf[q:q + 8], "big")
                q += 8
            if tf & 0x02:
                q += 4
            d_dur = d_size = d_flags = None
            if tf & 0x08:
                d_dur = int.from_bytes(buf[q:q + 4], "big")
                q += 4
            if tf & 0x10:
                d_size = int.from_bytes(buf[q:q + 4], "big")
                q += 4
            if tf & 0x20:
                d_flags = int.from_bytes(buf[q:q + 4], "big")
                q += 4
            base = base_off if base_off is not None else bs
            samples: list[tuple] = []
            tfdt_box = _mp4_path(buf, ps2, pe2, [b"tfdt"])
            tfdt = 0
            if tfdt_box:
                tfdt = int.from_bytes(buf[tfdt_box[0] + 4:tfdt_box[0] + (12 if buf[tfdt_box[0]] == 1 else 8)], "big")
            for t3, ps3, _pe3, _bs3, _be3 in _mp4_iter(buf, ps2, pe2):
                if t3 != b"trun":
                    continue
                tr = int.from_bytes(buf[ps3 + 1:ps3 + 4], "big")
                cnt = int.from_bytes(buf[ps3 + 4:ps3 + 8], "big")
                r = ps3 + 8
                doff = 0
                if tr & 0x01:
                    doff = int.from_bytes(buf[r:r + 4], "big", signed=True)
                    r += 4
                first_flags = None
                if tr & 0x04:
                    first_flags = int.from_bytes(buf[r:r + 4], "big")
                    r += 4
                off = base + doff
                for i in range(cnt):
                    dur, sz, fl, cts = d_dur, d_size, d_flags, 0
                    if tr & 0x100:
                        dur = int.from_bytes(buf[r:r + 4], "big")
                        r += 4
                    if tr & 0x200:
                        sz = int.from_bytes(buf[r:r + 4], "big")
                        r += 4
                    if tr & 0x400:
                        fl = int.from_bytes(buf[r:r + 4], "big")
                        r += 4
                    if tr & 0x800:
                        cts = int.from_bytes(buf[r:r + 4], "big", signed=buf[ps3] == 1)
                        r += 4
                    if i == 0 and first_flags is not None:
                        fl = first_flags
                    sz = sz or 0
                    samples.append((off, sz, dur or 0, cts, not ((fl or 0) & 0x10000)))
                    off += sz
            if samples:
                frags.append({"tfdt": tfdt, "samples": samples})
    return frags


def _fix_frag_durations(frags: list[dict], fallback_total: int = 0) -> list[tuple]:
    """用 tfdt 差值补全每段总时长；段内按固定帧长/等分拆到每个样本。"""
    out = []
    prev_base = 0
    for i, fr in enumerate(frags):
        samples = fr["samples"]
        n = len(samples)
        total = 0
        if i + 1 < len(frags) and frags[i + 1]["tfdt"] > fr["tfdt"]:
            total = frags[i + 1]["tfdt"] - fr["tfdt"]
        elif any(x[2] for x in samples):
            total = sum(x[2] for x in samples)

        have = [x[2] for x in samples if x[2] > 0]
        if len(have) == n:
            base = sorted(have)[n // 2]
        elif total:
            base = max(total // n, 1)
        else:
            base = prev_base or (fallback_total // n if fallback_total and n else 0)
        if not total:
            total = base * n
        if not total:
            out.extend(samples)
            continue
        durs = [base] * n
        rest = total - base * n
        if rest:
            durs[-1] += rest
        if durs[-1] <= 0:
            durs = [total // n] * n
            durs[-1] += total - sum(durs)
        prev_base = base
        for x, d in zip(samples, durs):
            out.append((x[0], x[1], d, x[3], x[4]))
    return out


def _mp4_read_tracks(path: str) -> list[dict]:
    """读 MP4 的 moov，把每条轨道的样本表展开成 [(offset,size,dur,cts,key)]。"""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            moov = _mp4_path(mm, 0, size, [b"moov"])
            if not moov:
                raise ValueError("MP4 缺少 moov")
            tracks = []
            for typ, ps, pe, _bs, _be in _mp4_iter(mm, *moov):
                if typ != b"trak":
                    continue
                mdia = _mp4_path(mm, ps, pe, [b"mdia"])
                if not mdia:
                    continue
                mdhd = _mp4_path(mm, mdia[0], mdia[1], [b"mdhd"])
                hdlr = _mp4_path(mm, mdia[0], mdia[1], [b"hdlr"])
                stbl = _mp4_path(mm, mdia[0], mdia[1], [b"minf", b"stbl"])
                if not (mdhd and hdlr and stbl):
                    continue
                kind = bytes(mm[hdlr[0] + 8:hdlr[0] + 12])
                tkhd = _mp4_path(mm, ps, pe, [b"tkhd"])
                track_id = _mp4_tkhd_id(mm, *tkhd) if tkhd else 0
                timescale, duration = _mp4_mdhd(mm, *mdhd)
                stsd = _mp4_path(mm, stbl[0], stbl[1], [b"stsd"])
                if not stsd:
                    continue
                entry, w, h = _mp4_stsd(mm, *stsd)

                stsz = _mp4_path(mm, stbl[0], stbl[1], [b"stsz"])
                stts = _mp4_path(mm, stbl[0], stbl[1], [b"stts"])
                ctts = _mp4_path(mm, stbl[0], stbl[1], [b"ctts"])
                stss = _mp4_path(mm, stbl[0], stbl[1], [b"stss"])
                stsc = _mp4_path(mm, stbl[0], stbl[1], [b"stsc"])
                stco = _mp4_path(mm, stbl[0], stbl[1], [b"stco"])
                co64 = _mp4_path(mm, stbl[0], stbl[1], [b"co64"])
                if not (stsz and stts and stsc and (stco or co64)):
                    continue

                const = int.from_bytes(mm[stsz[0] + 4:stsz[0] + 8], "big")
                n = int.from_bytes(mm[stsz[0] + 8:stsz[0] + 12], "big")
                if const:
                    sizes = [const] * n
                else:
                    base = stsz[0] + 12
                    sizes = [int.from_bytes(mm[base + 4 * i:base + 4 * i + 4], "big")
                             for i in range(n)]

                durs = []
                cnt = int.from_bytes(mm[stts[0] + 4:stts[0] + 8], "big")
                for i in range(cnt):
                    c, d = (int.from_bytes(mm[stts[0] + 8 + 8 * i:stts[0] + 12 + 8 * i], "big"),
                            int.from_bytes(mm[stts[0] + 12 + 8 * i:stts[0] + 16 + 8 * i], "big"))
                    durs.extend([d] * c)
                if len(durs) < n:
                    durs.extend([durs[-1] if durs else 0] * (n - len(durs)))

                cts = [0] * n
                if ctts:
                    cbase, signed = ctts[0] + 8, mm[ctts[0]] == 1
                    k = 0
                    for i in range(int.from_bytes(mm[ctts[0] + 4:ctts[0] + 8], "big")):
                        c = int.from_bytes(mm[cbase + 8 * i:cbase + 8 * i + 4], "big")
                        o = int.from_bytes(mm[cbase + 8 * i + 4:cbase + 8 * i + 8],
                                           "big", signed=signed)
                        for _ in range(c):
                            if k < n:
                                cts[k] = o
                            k += 1

                sync = set()
                if stss:
                    for i in range(int.from_bytes(mm[stss[0] + 4:stss[0] + 8], "big")):
                        sync.add(int.from_bytes(mm[stss[0] + 8 + 4 * i:stss[0] + 12 + 4 * i], "big"))

                chunks = []
                if stco:
                    for i in range(int.from_bytes(mm[stco[0] + 4:stco[0] + 8], "big")):
                        chunks.append(int.from_bytes(mm[stco[0] + 8 + 4 * i:stco[0] + 12 + 4 * i],
                                                     "big"))
                else:
                    for i in range(int.from_bytes(mm[co64[0] + 4:co64[0] + 8], "big")):
                        chunks.append(int.from_bytes(mm[co64[0] + 8 + 8 * i:co64[0] + 16 + 8 * i],
                                                     "big"))

                stsc_entries = []
                for i in range(int.from_bytes(mm[stsc[0] + 4:stsc[0] + 8], "big")):
                    b = stsc[0] + 8 + 12 * i
                    stsc_entries.append((int.from_bytes(mm[b:b + 4], "big"),
                                         int.from_bytes(mm[b + 4:b + 8], "big")))

                samples, pos = [], 0
                si = 0
                for ci, off in enumerate(chunks, 1):
                    while si + 1 < len(stsc_entries) and stsc_entries[si + 1][0] <= ci:
                        si += 1
                    spc = stsc_entries[si][1] if stsc_entries else n
                    for _ in range(spc):
                        if pos >= n:
                            break
                        samples.append((off, sizes[pos], durs[pos], cts[pos],
                                        (not sync) or (pos + 1) in sync))
                        off += sizes[pos]
                        pos += 1
                if not samples and track_id:
                    # fMP4（B站 DASH 的 m4s）：样本在 moof/trun 里
                    frags = _mp4_fragments(mm, 0, size, track_id)
                    if frags:
                        samples = _fix_frag_durations(frags, duration)
                        duration = sum(x[2] for x in samples)
                if not samples:
                    continue
                tracks.append({"kind": kind, "timescale": timescale, "duration": duration,
                               "entry": entry, "width": w, "height": h,
                               "samples": samples,
                               "bytes": sum(x[1] for x in samples)})
            return tracks
        finally:
            mm.close()


def _write_mp4(tracks: list[tuple[str, dict]], out_path: str) -> str:
    """把 [(源文件, 轨道)] 写成标准 MP4（faststart）。"""
    if not tracks:
        raise ValueError("没有可写入的轨道")
    ftyp = _mp4_box(b"ftyp", b"isom" + struct.pack(">I", 0x200) + b"isomiso2avc1mp41")
    total = sum(t["bytes"] for _p, t in tracks)

    def build(offs: list[int]) -> bytes:
        traks = []
        for i, ((_p, t), off) in enumerate(zip(tracks, offs), 1):
            kind = b"vide" if t["kind"] == b"vide" else b"soun"
            traks.append(_trak_box(
                i, kind, t["timescale"], t["duration"], t["entry"],
                [x[1] for x in t["samples"]], [x[2] for x in t["samples"]],
                [x[3] for x in t["samples"]], [x[4] for x in t["samples"]],
                off, t["width"], t["height"], volume=0x100 if kind == b"soun" else 0))
        movie_dur = max(t["duration"] * 1000 // max(t["timescale"], 1) for _p, t in tracks)
        mvhd = _mp4_full(b"mvhd", 0, 0, struct.pack(">IIII", 0, 0, 1000, movie_dur)
                         + struct.pack(">I", 0x10000) + struct.pack(">H", 0x100) + b"\x00\x00"
                         + b"\x00" * 8 + _MP4_MATRIX + b"\x00" * 24 + struct.pack(">I", len(tracks) + 1))
        return _mp4_box(b"moov", mvhd + b"".join(traks))

    probe = build([0] * len(tracks))
    offs, cur = [], len(ftyp) + len(probe) + 8
    for _p, t in tracks:
        offs.append(cur)
        cur += t["bytes"]
    moov = build(offs)
    faststart = len(moov) == len(probe)
    if not faststart:
        offs, cur = [], len(ftyp) + 8
        for _p, t in tracks:
            offs.append(cur)
            cur += t["bytes"]
        moov = build(offs)

    with open(out_path, "wb") as out:
        out.write(ftyp)
        if faststart:
            out.write(moov)
        out.write(struct.pack(">I", 8 + total) + b"mdat")
        for path, t in tracks:
            with open(path, "rb") as fi:
                mm = mmap.mmap(fi.fileno(), 0, access=mmap.ACCESS_READ)
                try:
                    for off, sz, _d, _c, _k in t["samples"]:
                        out.write(mm[off:off + sz])
                finally:
                    mm.close()
        if not faststart:
            out.write(moov)
    if os.path.getsize(out_path) <= total:
        raise ValueError("合并结果异常")
    return out_path


def _merge_mp4_tracks(video_path: str, audio_path: str | None, out_path: str) -> str:
    """把 DASH 的视频 m4s + 音频 m4s 合成一个标准 MP4（无需 ffmpeg）。"""
    v = next((t for t in _mp4_read_tracks(video_path) if t["kind"] == b"vide"), None)
    if not v:
        raise ValueError("视频轨里没有 vide 轨")
    items = [(video_path, v)]
    if audio_path:
        a = next((t for t in _mp4_read_tracks(audio_path) if t["kind"] == b"soun"), None)
        if a:
            items.append((audio_path, a))
    return _write_mp4(items, out_path)


def _remux_mp4_file(src: str, out_path: str) -> str:
    """fMP4（moof 分片）→ 标准 MP4，音视频轨一起保留。"""
    tracks = _mp4_read_tracks(src)
    video = [t for t in tracks if t["kind"] == b"vide"]
    audio = [t for t in tracks if t["kind"] == b"soun"]
    items = [(src, t) for t in video[:1] + audio[:1]]
    if not items:
        raise ValueError("文件里没有可用的音视频轨")
    return _write_mp4(items, out_path)


def _hls_text(url: str, headers: dict) -> str:
    return http_get(url, headers, timeout=25).read().decode("utf-8", "ignore")


def hls_download(url: str, out_path: str, headers: dict, force: bool = False) -> str:
    """下载 HLS：master 选最高码率 → 分片并发下载（AES-128 解密）→ 拼成 MP4。

    有 ffmpeg 用 ffmpeg 转封装，没有就用内置纯 Python 引擎；支持独立音频轨合并。
    """
    txt = _hls_text(url, headers)
    if "#EXTM3U" not in txt:
        raise DownloadError("m3u8 内容无效")

    audio_url = None
    if "#EXT-X-MEDIA" in txt:  # 独立音频轨（常见于大站的多码率流）
        for ln in (x.strip() for x in txt.splitlines()):
            if ln.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in ln:
                um = re.search(r'URI="([^"]+)"', ln)
                if not um:
                    continue
                if audio_url is None or "DEFAULT=YES" in ln:
                    audio_url = urllib.parse.urljoin(url, um.group(1))
                if "DEFAULT=YES" in ln:
                    break

    if "#EXT-X-STREAM-INF" in txt:  # master playlist，挑最高带宽
        lines = [ln.strip() for ln in txt.splitlines()]
        best, best_bw = None, -1
        for i, ln in enumerate(lines):
            if not ln.startswith("#EXT-X-STREAM-INF"):
                continue
            m = re.search(r"BANDWIDTH=(\d+)", ln)
            bw = int(m.group(1)) if m else 0
            for nxt in lines[i + 1:]:
                if nxt and not nxt.startswith("#"):
                    if bw > best_bw:
                        best_bw, best = bw, urllib.parse.urljoin(url, nxt)
                    break
        if best:
            url = best
            txt = _hls_text(url, headers)
            print(f"  HLS 码率: {best_bw // 1000} kbps")

    cur_key = cur_iv = init_uri = None
    init_range = None
    pending_range = None
    range_off = 0
    segs: list[tuple] = []
    for ln in (x.strip() for x in txt.splitlines()):
        if ln.startswith("#EXT-X-KEY"):
            m = re.search(r"METHOD=([A-Z0-9-]+)", ln)
            method = m.group(1) if m else ""
            if method == "NONE":
                cur_key = cur_iv = None
            elif "AES-128" in method:
                um = re.search(r'URI="([^"]+)"', ln)
                vm = re.search(r"IV=0x([0-9A-Fa-f]+)", ln)
                cur_key = urllib.parse.urljoin(url, um.group(1)) if um else None
                cur_iv = vm.group(1) if vm else None
            else:
                raise DownloadError(f"不支持的分片加密方式：{method}")
        elif ln.startswith("#EXT-X-MAP"):
            um = re.search(r'URI="([^"]+)"', ln)
            if um:
                init_uri = urllib.parse.urljoin(url, um.group(1))
                rm = re.search(r'BYTERANGE="(\d+)(?:@(\d+))?"', ln)
                init_range = (int(rm.group(2) or 0), int(rm.group(1))) if rm else None
        elif ln.startswith("#EXT-X-BYTERANGE"):
            bm = re.search(r"(\d+)(?:@(\d+))?", ln)
            if bm:
                if bm.group(2) is not None:
                    range_off = int(bm.group(2))
                pending_range = (range_off, int(bm.group(1)))
                range_off += int(bm.group(1))
        elif ln and not ln.startswith("#"):
            segs.append((urllib.parse.urljoin(url, ln), cur_key, cur_iv, pending_range))
            pending_range = None
    if not segs:
        raise DownloadError("m3u8 里没有分片")

    print(f"  分片: {len(segs)} 个{'（AES-128 加密）' if any(s[1] for s in segs) else ''}")

    try:
        from Crypto.Cipher import AES
    except ImportError:
        AES = None
    if any(s[1] for s in segs) and AES is None:
        raise DownloadError("分片已加密，需要 pycryptodome：pip install pycryptodome")

    tmpdir = tempfile.mkdtemp(prefix="hls_")
    key_cache: dict[str, bytes] = {}
    total = [0]
    t0 = time.time()

    def fetch(job):
        idx, (seg_url, kurl, iv, rng) = job
        hdrs = headers
        if rng:
            hdrs = dict(headers or {})
            hdrs["Range"] = f"bytes={rng[0]}-{rng[0] + rng[1] - 1}"
        last = None
        for attempt in range(3):
            try:
                data = http_get(seg_url, hdrs, timeout=60).read()
                break
            except Exception as e:  # noqa: BLE001
                last = e
                time.sleep(1 + attempt)
        else:
            raise DownloadError(f"分片 {idx} 下载失败：{last}")
        if kurl:
            if kurl not in key_cache:
                key_cache[kurl] = http_get(kurl, headers, timeout=25).read()
            ivb = bytes.fromhex(iv) if iv else idx.to_bytes(16, "big")
            data = AES.new(key_cache[kurl], AES.MODE_CBC, ivb).decrypt(data)
        p = os.path.join(tmpdir, f"{idx:06d}.part")
        with open(p, "wb") as f:
            f.write(data)
        total[0] += len(data)
        spd = total[0] / max(time.time() - t0, .001) / (1 << 20)
        print(f"\r  {len(os.listdir(tmpdir))}/{len(segs)} 片  "
              f"{fmt_size(total[0])}  {spd:.1f} MB/s", end="", flush=True)
        return p

    parts = []
    try:
        with ThreadPoolExecutor(max_workers=8) as ex:
            parts = list(ex.map(fetch, enumerate(segs)))
        print()

        has_ffmpeg = bool(shutil.which("ffmpeg"))
        base = os.path.splitext(os.path.basename(out_path))[0]
        folder = os.path.dirname(out_path) or "."
        os.makedirs(folder, exist_ok=True)

        init_bytes = b""
        if init_uri:
            ih = headers
            if init_range:
                ih = dict(headers or {})
                ih["Range"] = f"bytes={init_range[0]}-{init_range[0] + init_range[1] - 1}"
            init_bytes = http_get(init_uri, ih, timeout=30).read()
        is_fmp4 = init_bytes[4:8] == b"ftyp"  # EXT-X-MAP 给的是 fMP4 init 段

        out = os.path.join(folder, base + (".mp4" if is_fmp4 else ".ts"))
        if os.path.exists(out) and not force:
            out = unique_path(out)

        with open(out, "wb") as fo:
            if init_bytes:
                fo.write(init_bytes)
            for p in parts:
                with open(p, "rb") as fi:
                    shutil.copyfileobj(fi, fo, 1 << 22)

        if is_fmp4:
            # 分片式 fMP4（moof）有些老播放器不认，整理成普通 MP4
            try:
                tmp_mp4 = out + ".remux.mp4"
                _remux_mp4_file(out, tmp_mp4)
                os.replace(tmp_mp4, out)
                print("  已整理为标准 MP4（可直接播放）")
            except Exception as e:  # noqa: BLE001
                print(f"  [!] fMP4 整理失败（{e}），保留分片式 MP4")
        if has_ffmpeg and not is_fmp4:
            mp4 = os.path.join(folder, base + ".mp4")
            if os.path.exists(mp4) and not force:
                mp4 = unique_path(mp4)
            r = subprocess.run(["ffmpeg", "-y", "-i", out, "-c", "copy",
                                "-bsf:a", "aac_adtstoasc", mp4],
                               capture_output=True)
            if r.returncode == 0 and os.path.exists(mp4) and os.path.getsize(mp4) > 0:
                os.remove(out)
                out = mp4
            elif os.path.exists(mp4):
                os.remove(mp4)
        elif not is_fmp4:
            # 没有 ffmpeg 也不将就：内置纯 Python 转封装，直接出标准 MP4
            mp4 = os.path.join(folder, base + ".mp4")
            if os.path.exists(mp4) and not force:
                mp4 = unique_path(mp4)
            try:
                _remux_ts_to_mp4(out, mp4)
                os.remove(out)
                out = mp4
                print("  已转封装为 MP4（内置引擎，无需 ffmpeg）")
            except Exception as e:  # noqa: BLE001
                print(f"  [!] 自动转 MP4 失败（{e}），保留 .ts")

        # 独立音频轨：单独下完再合并，保证有声音
        if audio_url:
            print("  独立音轨: 单独下载后合并")
            aout = None
            try:
                abase = os.path.join(folder, base + ".audio")
                aout = hls_download(audio_url, abase + ".mp4", headers, force=True)
                if aout.lower().endswith(".ts"):
                    m4a = abase + ".m4a.mp4"
                    _ts_audio_to_mp4(aout, m4a)
                    os.remove(aout)
                    aout = m4a
                if out.lower().endswith(".mp4"):
                    tmp = out + ".merge.mp4"
                    _merge_mp4_tracks(out, aout, tmp)
                    os.replace(tmp, out)
                    print("  已合并音轨")
                else:
                    print("  [!] 视频不是 MP4，跳过音轨合并")
            except Exception as e:  # noqa: BLE001
                print(f"  [!] 音轨合并失败（{e}）")
            finally:
                if aout:
                    try:
                        os.remove(aout)
                    except OSError:
                        pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    size = os.path.getsize(out)
    if size == 0:
        raise DownloadError("拼接结果为空")
    print(f"OK: {out} ({fmt_size(size)})")
    return out


class _QuietYTDLP:
    """吞掉 yt-dlp 自己的日志，统一由本程序输出。"""

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        pass


def _ytdlp_progress(d: dict) -> None:
    """yt-dlp 下载进度（替换它自带的输出，保持和本程序一致的样式）。"""
    if d.get("status") == "downloading":
        done = d.get("downloaded_bytes") or 0
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        if total:
            print(f"\r  {min(done * 100 // total, 100):3d}%  {fmt_size(done)} / {fmt_size(total)}",
                  end="", flush=True)
        else:
            print(f"\r  {fmt_size(done)}", end="", flush=True)
    elif d.get("status") == "finished":
        print()


def yt_dlp_dl(url: str, out_dir: str, force: bool = False) -> str:
    """yt-dlp 通道（已内置）：独立可用，也是任何平台失败后的自动兜底。"""
    try:
        import yt_dlp
        from yt_dlp.utils import DownloadError as YtError
    except ImportError:
        raise DownloadError(
            "未找到 yt-dlp：单文件版本应内置；源码版请 pip install yt-dlp，"
            "或把 yt_dlp 放到 vendor/ 后用 make_pyz.py 重新打包")

    os.makedirs(out_dir, exist_ok=True)
    # 没有 ffmpeg 时只能要「音视频同在一个文件」的格式，否则 yt-dlp 会因无法合并而中止
    if shutil.which("ffmpeg"):
        fmt = "b[ext=mp4]/b/bv*+ba"
    else:
        fmt = ("b[ext=mp4][acodec!=none][vcodec!=none]/"
               "b[acodec!=none][vcodec!=none]/b[ext=mp4]/b")
    opts = {
        "outtmpl": os.path.join(out_dir, "%(title).90s.%(ext)s"),
        "quiet": True, "no_warnings": True, "noprogress": True,
        "retries": 3, "noplaylist": True, "overwrites": force,
        "format": fmt, "merge_output_format": "mp4",
        "progress_hooks": [_ytdlp_progress], "logger": _QuietYTDLP(),
    }
    print("  [yt-dlp] 解析中…")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if info.get("_type") == "playlist" and info.get("entries"):
                info = info["entries"][0]
            path = ydl.prepare_filename(info)
    except YtError as e:
        msg = re.sub(r"^ERROR:\s*", "", str(e)).strip()
        if "ffmpeg" in msg.lower():
            msg += "（安装 ffmpeg 后可下此站的分离音视频流）"
        raise DownloadError(msg)
    if not os.path.exists(path):
        raise DownloadError("yt-dlp 已执行但未找到输出文件")
    print(f"OK: {path} ({fmt_size(os.path.getsize(path))})")
    return path


def has_ytdlp() -> bool:
    try:
        import yt_dlp  # noqa: F401
        return True
    except ImportError:
        return False


def generic(url: str, out_dir: str, force: bool = False) -> str:
    """未知站点通用下载：静态解析 → 浏览器抓包 → 直链 / HLS 分片。"""
    hdrs = {"User-Agent": UA_DESKTOP}
    final_url, html, title = url, "", ""

    # 输入本身就是媒体直链
    if _is_media_url(url):
        name = urllib.parse.unquote(os.path.basename(urllib.parse.urlparse(url).path))
        title = os.path.splitext(name)[0] or "video"
        print(f"  直接媒体链接: {title}")
        h = dict(hdrs, Referer=url)
        if any(e in url.lower().split("?")[0] for e in HLS_EXT):
            return hls_download(url, os.path.join(out_dir, sanitize(title) + ".ts"), h, force)
        return download(url, os.path.join(out_dir, sanitize(title) + ".mp4"), h, force)

    try:
        resp = http_get(url, dict(hdrs, Referer=url))
        html = resp.read().decode("utf-8", "ignore")
        final_url = resp.geturl()
        title = _page_title(html)
        print(f"  页面: {final_url[:120]}")
        if title:
            print(f"  标题: {title}")
    except Exception as e:  # noqa: BLE001
        print(f"  页面读取失败（{e}），直接转浏览器嗅探")

    cookie = ""
    best = _pick_candidate(_collect_candidates(html, final_url), hdrs)

    if not best:
        print("  静态解析未命中，启动无头浏览器嗅探…")
        hits, cookie, btitle = _browser_sniff(final_url)
        title = title or btitle
        if hits:
            print(f"  嗅探到 {len(hits)} 个候选地址")
        h2 = dict(hdrs)
        if cookie:
            h2["Cookie"] = cookie
        best = _pick_candidate(hits, h2)

    if not best:
        raise DownloadError("页面里没有可嗅探到的视频源（可能是 DRM/加密流或纯图文）")

    print(f"  选中: {best['kind'].upper()} {best['url'][:120]}")
    h = dict(hdrs, Referer=final_url)
    if cookie:
        h["Cookie"] = cookie
    if not title:
        title = urllib.parse.urlparse(final_url).hostname or "video"

    if best["kind"] == "hls":
        return hls_download(best["url"], os.path.join(out_dir, sanitize(title) + ".ts"), h, force)
    return download(best["url"], os.path.join(out_dir, sanitize(title) + ".mp4"), h, force)


# ============================ 判定层 ============================
SOURCE_NAMES = {
    "yangshipin": "央视频",
    "weixin": "微信公众号",
    "bilibili": "哔哩哔哩",
    "kuaishou": "快手",
    "douyin": "抖音",
    "generic": "通用嗅探（未知站点）",
    "ytdlp": "yt-dlp 通道（内置）",
}

# 域名后缀 -> 平台。按 hostname 精确后缀比对，避免文案提到别家名字就误判。
DOMAIN_RULES = (
    ("mp.weixin.qq.com", "weixin"),
    ("yangshipin.cn", "yangshipin"),
    ("yangshipin.com", "yangshipin"),
    ("yspapp.cn", "yangshipin"),  # 央视频官方短链域名
    ("bilibili.com", "bilibili"),
    ("b23.tv", "bilibili"),
    ("kuaishou.com", "kuaishou"),
    ("chenzhongtech.com", "kuaishou"),
    ("gifshow.com", "kuaishou"),
    ("kwaicdn.com", "kuaishou"),
    ("douyin.com", "douyin"),
    ("iesdouyin.com", "douyin"),
)

URL_RE = re.compile(r"https?://[^\s\u4e00-\u9fff\"'<>）)】]+", re.I)


def extract_urls(text: str) -> list[str]:
    return URL_RE.findall(text or "")


def detect_source(text: str) -> tuple[str | None, str, str]:
    """判定来源，返回 (平台, 依据, 规范化链接)。三级判定，不做网络试错。"""
    text = (text or "").strip()
    if not text:
        return None, "输入为空", ""

    urls = extract_urls(text)

    # ① 域名匹配（最可靠）
    for u in urls:
        try:
            host = (urllib.parse.urlparse(u).hostname or "").lower()
        except ValueError:
            continue
        if not host:
            continue
        for suffix, src in DOMAIN_RULES:
            if host == suffix or host.endswith("." + suffix):
                return src, f"域名 {host}", u

    fallback = urls[0] if urls else text

    # ② 作品 ID 特征
    m = re.search(BILI_BV_RE, text)
    if m:
        return "bilibili", f"BV 号 {m.group(1)}", fallback
    m = re.search(r"\bav(\d+)", text, re.I)
    if m:
        return "bilibili", f"av 号 av{m.group(1)}", fallback
    m = re.search(r"(?<!\d)(\d{19})(?!\d)", text)
    if m:
        return "douyin", f"抖音作品 ID {m.group(1)}", fallback

    # ③ 分享文案关键词兜底
    low = text.lower()
    for kws, src in (
        (("抖音", "douyin"), "douyin"),
        (("快手", "kuaishou"), "kuaishou"),
        (("哔哩哔哩", "b站", "bilibili"), "bilibili"),
        (("央视频", "yangshipin"), "yangshipin"),
        (("公众号", "mp.weixin"), "weixin"),
    ):
        if any(k in low for k in kws):
            return src, f"文案关键词「{kws[0]}」", fallback

    if urls:
        return "generic", f"未知站点 {urls[0][:60]}，走通用嗅探", urls[0]
    return None, "未识别到链接或作品 ID", ""


# 平台 -> 处理器（判定后直接查表，不逐个尝试）
HANDLERS = {
    "yangshipin": yangshipin,
    "weixin": weixin,
    "bilibili": bilibili,
    "kuaishou": kuaishou,
    "douyin": douyin,
    "generic": generic,
    "ytdlp": yt_dlp_dl,
}


# ============================ 主流程 ============================
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=PROG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="统一视频下载器：央视频 / 微信公众号 / 哔哩哔哩 / 快手 / 抖音 + 未知站点通用嗅探",
        epilog="""示例:
  python H_seftom.py "https://www.bilibili.com/video/BV1xx411c7mD"
  python H_seftom.py "7.88 复制打开抖音… https://v.douyin.com/xxxx/" -o D:/视频
  python H_seftom.py "<链接>" --detect          # 只看来源判定
  python H_seftom.py "BV1xx411c7mD" --as bilibili
  python H_seftom.py --bili-login              # 扫码登录 B站（之后自动 1080P+）
""",
    )
    p.add_argument("items", nargs="*", metavar="链接/分享文字",
                   help="视频链接或分享文案，可给多个（每个之间用空格分隔）")
    p.add_argument("-o", "--out", default=OUT_DIR, metavar="目录",
                   help=f"保存目录（默认 {OUT_DIR}）")
    p.add_argument("-d", "--detect", action="store_true",
                   help="只判定来源并打印，不下载")
    p.add_argument("--as", dest="force_src", choices=sorted(HANDLERS), metavar="平台",
                   help="强制指定平台：" + " / ".join(sorted(HANDLERS)))
    p.add_argument("-f", "--force", action="store_true", help="覆盖同名文件（默认自动改名保留旧的）")
    p.add_argument("--yt-dlp", dest="use_ytdlp", action="store_true",
                   help="直接用 yt-dlp 下载（跳过本程序自己的解析）")
    p.add_argument("--no-fallback", action="store_true",
                   help="禁用自动兜底（默认本程序失败后会自动改用 yt-dlp 再试一次）")
    p.add_argument("--bili-login", action="store_true",
                   help="扫码登录 B站并保存 SESSDATA（之后自动下 1080P+）")
    p.add_argument("--bili-logout", action="store_true",
                   help="删除本地保存的 B站登录信息")
    p.add_argument("--play", action="store_true",
                   help="下载完成后用系统默认播放器打开（MP4 双击即可播）")
    p.add_argument("-V", "--version", action="version", version=f"{PROG} {__version__}")
    return p


def open_file(path: str) -> None:
    """用系统默认程序打开（不依赖任何额外工具）。"""
    try:
        if os.name == "nt":
            os.startfile(path)  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception as e:  # noqa: BLE001
        print(f"  [!] 打开失败：{e}")


def run_one(item: str, args: argparse.Namespace) -> str | None:
    """处理单个输入，返回输出路径（detect 模式返回 None）。"""
    if args.force_src:
        src, why, canon = args.force_src, "手动指定 --as", (extract_urls(item) or [item])[0]
    else:
        src, why, canon = detect_source(item)

    if not src:
        raise DownloadError(f"无法识别视频来源（{why}）")

    print(f"[来源] {SOURCE_NAMES.get(src, src)}  ←  {why}")
    if args.detect:
        if canon:
            print(f"[链接] {canon[:200]}")
        return None

    target = canon or item
    print(f"[链接] {target[:200]}")
    print(f"[目录] {args.out}")

    if args.use_ytdlp:
        return yt_dlp_dl(target, args.out, args.force)

    try:
        return HANDLERS[src](target, args.out, args.force)
    except DownloadError as e:
        # 本程序处理不了时，自动换 yt-dlp 再试一次（本身就是 yt-dlp 通道就不重复）
        if src == "ytdlp" or args.no_fallback or not has_ytdlp():
            raise
        print(f"  [!] 本程序未能下载（{e}）")
        print("  → 自动改用 yt-dlp 再试一次…")
        try:
            return yt_dlp_dl(target, args.out, args.force)
        except Exception as e2:  # noqa: BLE001
            raise DownloadError(f"两条通道都没成功\n  本程序：{e}\n  yt-dlp：{e2}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.bili_login:
        return bili_login()
    if args.bili_logout:
        cfg = load_config()
        if cfg.pop("bili_sessdata", None) is not None:
            save_config(cfg)
            print("OK: 已删除本地保存的 B站登录信息")
        else:
            print("没有保存过 B站登录信息")
        return 0

    if not args.items:
        build_parser().print_help()
        return 2

    ok, fail = 0, 0
    for idx, item in enumerate(args.items, 1):
        if len(args.items) > 1:
            print(f"\n===== [{idx}/{len(args.items)}] =====")
        try:
            out = run_one(item, args)
            if args.play and out:
                open_file(out)
            ok += 1
        except KeyboardInterrupt:
            print("\n已中断")
            return 130
        except DownloadError as e:
            print(f"ERROR: {e}")
            fail += 1
        except Exception as e:  # noqa: BLE001
            print(f"ERROR: 未预期异常 {type(e).__name__}: {e}")
            traceback.print_exc(limit=3)
            fail += 1

    if len(args.items) > 1:
        print(f"\n完成：成功 {ok} 个，失败 {fail} 个")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
