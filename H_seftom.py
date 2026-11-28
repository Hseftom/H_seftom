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
    B站     playurl 用 fnval=1（durl 单文件 muxed），匿名 720P 且免 ffmpeg；
            支持 b23.tv 短链、BV/av 号、多 P；设 BILI_SESSDATA 可上 1080P+。
    快手    移动端分享页 v.m.chenzhongtech.com/fw/photo/{id} 内嵌无水印直链，
            优先 hd 高清档；接口版会触发验证码，所以只抓 HTML。
    抖音    无头 Edge 打开视频页，抖音下发访客 cookie，截获 aweme/detail 响应，
            按码率选最高可播直链；无需账号、cookie、签名。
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
HLS 若本机有 ffmpeg 会自动封装成 mp4，否则保留 .ts（播放器可直接播放）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

__version__ = "2.3"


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
             force: bool = False, retries: int = 3, timeout: int = 60) -> str:
    """流式下载 + 进度 + 重试 + ftyp 校验。返回最终文件路径。"""
    if os.path.exists(out_path) and os.path.getsize(out_path) > 0 and not force:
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
            if b"ftyp" not in head and not out_path.lower().endswith(".m3u8"):
                raise DownloadError(f"文件头异常 {head[:8]!r}，可能不是可播放 MP4")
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


def yangshipin(url: str, out_dir: str, force: bool = False) -> str:
    try:
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import pad
    except ImportError:
        raise DownloadError("需要 pycryptodome：pip install pycryptodome")

    m = re.search(r"vid=([a-z0-9]+)", url)
    if not m:
        html = http_get(url, {"User-Agent": UA_DESKTOP}).read().decode("utf-8", "ignore")
        m = re.search(r"vid=([a-z0-9]+)", html) or re.search(r'"vid":"([a-z0-9]+)"', html)
        if not m:
            raise DownloadError("无法从链接解析 video id")
    vid = m.group(1)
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


def bilibili(url: str, out_dir: str, force: bool = False) -> str:
    bid = bilibili_id(url)
    if not bid:
        raise DownloadError("无法解析 B站视频 ID（BV 号 / av 号 / b23.tv 短链）")

    pm = re.search(r"[?&]p=(\d+)", url)
    page_no = int(pm.group(1)) if pm else 1

    hdrs = {"User-Agent": BILI_UA, "Referer": "https://www.bilibili.com/"}
    sessdata = os.environ.get("BILI_SESSDATA", "").strip()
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

    # fnval=1 → durl（muxed 单文件），免 ffmpeg；匿名最高 720P
    pd = http_json(f"https://api.bilibili.com/x/player/playurl?{key}&cid={cid}"
                   "&qn=112&fnval=1&fourk=1", hdrs).get("data") or {}
    durl = pd.get("durl") or []
    if not durl:
        hint = "" if sessdata else "（番剧/付费内容需设置 BILI_SESSDATA）"
        raise DownloadError(f"未取到视频流{hint}")

    accept = pd.get("accept_description") or []
    quality = pd.get("quality")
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
    """按码率选最高且可播放的直链（参考 yt-dlp 的 _parse_aweme_video_app）。"""
    v = detail.get("video", {}) or {}
    desc = (detail.get("desc") or "").strip()
    author = (detail.get("author") or {}).get("nickname", "")

    urls: list[str] = []
    pa = v.get("play_addr") or {}
    if pa.get("url_list"):
        urls.extend(pa["url_list"])
    for br in sorted((v.get("bit_rate") or []), key=lambda x: -(x.get("bit_rate") or 0)):
        bpa = br.get("play_addr") or {}
        # bytevc1 / bytevc2 是字节自研 h265/vvc，普通播放器打不开
        if bpa.get("url_list") and "bytevc" not in bpa.get("url_key", ""):
            urls.extend(bpa["url_list"])
    da = v.get("download_addr") or {}
    if da.get("url_list"):
        urls.extend(da["url_list"])
    return (urls[0] if urls else None), desc, author


def douyin(url: str, out_dir: str, force: bool = False) -> str:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise DownloadError("需要 playwright：pip install playwright（复用系统 Edge，无需 install chromium）")

    aid = douyin_id(url)
    if not aid:
        raise DownloadError("无法解析抖音作品 ID")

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
        browser = None
        for ch in ("msedge", "chrome"):
            try:
                browser = p.chromium.launch(channel=ch, headless=True,
                                            args=["--mute-audio"])
                break
            except Exception:  # noqa: BLE001
                continue
        if browser is None:
            try:
                browser = p.chromium.launch(headless=True, args=["--mute-audio"])
            except Exception:  # noqa: BLE001
                raise DownloadError("找不到可用浏览器（Edge/Chrome），或执行 playwright install chromium")

        ctx = browser.new_context(locale="zh-CN", user_agent=DOUYIN_UA)
        try:
            page = ctx.new_page()
            page.on("response", on_response)
            page.goto(f"https://www.douyin.com/video/{aid}",
                      wait_until="domcontentloaded", timeout=60000)
            for _ in range(25):
                if found.get("d"):
                    break
                page.wait_for_timeout(1000)

            detail = found.get("d")
            if detail:
                vurl, desc, author = _douyin_pick_best(detail)
                print(f"  标题: {desc[:60] or aid}")
                if author:
                    print(f"  作者: {author}")
            else:
                vurl, desc = (media[0] if media else None), aid
            if not vurl:
                raise DownloadError("没抓到视频地址（图文作品暂不支持）")

            out = os.path.join(out_dir, sanitize(desc or aid) + ".mp4")
            if not force:
                out = unique_path(out)
            os.makedirs(os.path.dirname(out) or ".", exist_ok=True)

            print("  下载中…")
            resp = ctx.request.get(vurl, headers={"Referer": "https://www.douyin.com/"},
                                   timeout=180000)
            body = resp.body()
            with open(out, "wb") as f:
                f.write(body)
            with open(out, "rb") as f:
                head = f.read(16)
            if not body:
                raise DownloadError("下载内容为空")
            if b"ftyp" not in head:
                raise DownloadError(f"文件头异常 {head[:8]!r}，可能不是可播放 MP4")
            print(f"OK: {out} ({fmt_size(len(body))})")
            return out
        finally:
            browser.close()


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
        browser = None
        for ch in ("msedge", "chrome"):
            try:
                browser = p.chromium.launch(channel=ch, headless=True,
                                            args=["--mute-audio",
                                                  "--autoplay-policy=no-user-gesture-required"])
                break
            except Exception:  # noqa: BLE001
                continue
        if browser is None:
            try:
                browser = p.chromium.launch(headless=True,
                                            args=["--autoplay-policy=no-user-gesture-required"])
            except Exception:  # noqa: BLE001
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


def _hls_text(url: str, headers: dict) -> str:
    return http_get(url, headers, timeout=25).read().decode("utf-8", "ignore")


def hls_download(url: str, out_path: str, headers: dict, force: bool = False) -> str:
    """下载 HLS：master 选最高码率 → 分片并发下载（AES-128 解密）→ 拼接。

    本机有 ffmpeg 就封装成 mp4，否则保留 .ts。
    """
    txt = _hls_text(url, headers)
    if "#EXTM3U" not in txt:
        raise DownloadError("m3u8 内容无效")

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
    segs: list[tuple[str, str | None, str | None]] = []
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
        elif ln and not ln.startswith("#"):
            segs.append((urllib.parse.urljoin(url, ln), cur_key, cur_iv))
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
        idx, (seg_url, kurl, iv) = job
        last = None
        for attempt in range(3):
            try:
                data = http_get(seg_url, headers, timeout=60).read()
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
        out = os.path.join(os.path.dirname(out_path) or ".",
                           os.path.splitext(os.path.basename(out_path))[0] + ".ts")
        if os.path.exists(out) and not force:
            out = unique_path(out)
        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)

        with open(out, "wb") as fo:
            if init_uri:
                fo.write(http_get(init_uri, headers, timeout=30).read())
            for p in parts:
                with open(p, "rb") as fi:
                    shutil.copyfileobj(fi, fo, 1 << 22)

        if has_ffmpeg:
            mp4 = os.path.splitext(out)[0] + ".mp4"
            r = subprocess.run(["ffmpeg", "-y" if force else "-n", "-i", out,
                                "-c", "copy", "-bsf:a", "aac_adtstoasc", mp4],
                               capture_output=True)
            if r.returncode == 0 and os.path.exists(mp4):
                os.remove(out)
                out = mp4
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
    p.add_argument("-V", "--version", action="version", version=f"{PROG} {__version__}")
    return p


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
            raise DownloadError(f"{e}；yt-dlp 兜底也失败：{e2}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.items:
        build_parser().print_help()
        return 2

    ok, fail = 0, 0
    for idx, item in enumerate(args.items, 1):
        if len(args.items) > 1:
            print(f"\n===== [{idx}/{len(args.items)}] =====")
        try:
            run_one(item, args)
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
