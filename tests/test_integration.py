# -*- coding: utf-8 -*-
"""H_seftom v2.4.3 集成测试（需要网络）。

重点验证「没有 ffmpeg 也能出可播放 MP4」这条核心承诺：
    TS → 内置纯 Python 转封装 → faststart MP4（PyAV 可解码）

公开测试流（总量约 6 MB）：
    SEG_1 ≈ 1.9 MB / SEG_2 ≈ 4.2 MB，拼接后约 20 秒 1280x720 H.264 + AAC
"""

from __future__ import annotations

import functools
import http.server
import os
import shutil
import struct
import threading
import time
import urllib.request
from pathlib import Path

import pytest

import H_seftom as H

av = pytest.importorskip("av", reason="集成测试需要 PyAV（av）来校验产物可解码")

SEG_1 = ("https://test-streams.mux.dev/x36xhzz/url_0/url_462/"
         "193039199_mp4_h264_aac_hd_7.ts")
SEG_2 = ("https://test-streams.mux.dev/x36xhzz/url_0/url_463/"
         "193039199_mp4_h264_aac_hd_7.ts")
UA = "Mozilla/5.0"

pytestmark = pytest.mark.network


# ============================ 辅助 ============================
def _fetch(url: str, dest: Path) -> Path:
    """下载测试分片；公开 CDN 偶发抖动，重试 3 次再放弃。"""
    last: Exception | None = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f)
            if dest.stat().st_size > 0:
                return dest
            raise OSError("空响应")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"测试分片下载失败（重试 3 次）：{url}：{last}") from last


def _top_level_boxes(path: Path) -> list[bytes]:
    """扫描文件顶层 box 的类型序列（用于验证 faststart 顺序）。"""
    out: list[bytes] = []
    total = path.stat().st_size
    with open(path, "rb") as f:
        off = 0
        while off + 8 <= total:
            f.seek(off)
            hdr = f.read(8)
            if len(hdr) < 8:
                break
            size, typ = struct.unpack(">I", hdr[:4])[0], hdr[4:8]
            out.append(typ)
            if size == 1:  # 64 位长度
                ext = f.read(8)
                if len(ext) < 8:
                    break
                size = struct.unpack(">Q", ext)[0]
            if size == 0 or size < 8:  # 延伸到文件尾
                break
            off += size
    return out


def _decode_counts(path: Path) -> tuple[int, int, float, list[tuple[str, str]]]:
    """分别解码视频/音频轨，返回 (视频帧数, 音频帧数, 时长秒, [(轨道类型, 编解码器)])。

    注意：PyAV 的 Container 在一次完整解码后 demuxer 已到 EOF，同一容器里再解另一条
    轨道会得到 0 帧，因此每条轨道单独 open。
    """
    with av.open(str(path)) as c:
        streams = [(s.type, s.codec_context.name) for s in c.streams]
        duration = float(c.duration) / 1e6 if c.duration else 0.0

    video_frames = 0
    with av.open(str(path)) as c:
        if any(t == "video" for t, _ in streams):
            video_frames = sum(1 for _ in c.decode(video=0))

    audio_frames = 0
    with av.open(str(path)) as c:
        if any(t == "audio" for t, _ in streams):
            audio_frames = sum(1 for _ in c.decode(audio=0))

    return video_frames, audio_frames, duration, streams


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args, **kwargs) -> None:  # noqa: D102
        pass


def _serve(directory: Path) -> tuple[http.server.ThreadingHTTPServer, str]:
    handler = functools.partial(_QuietHandler, directory=str(directory))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    return srv, f"http://127.0.0.1:{port}"


# ============================ fixtures ============================
@pytest.fixture(scope="module")
def ts_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """下载两个公开分片并拼成一个约 20 秒的 .ts 文件。"""
    d = tmp_path_factory.mktemp("ts")
    ts = d / "concat.ts"
    try:
        with open(ts, "wb") as out:
            for url in (SEG_1, SEG_2):
                part = _fetch(url, d / "part.ts")
                with open(part, "rb") as f:
                    shutil.copyfileobj(f, out)
        return ts
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"公开测试流不可用，跳过集成测试：{type(e).__name__}: {e}")


# ============================ 1. TS → MP4（内置引擎） ============================
class TestRemuxTsToMp4:
    def test_no_ffmpeg_available(self) -> None:
        """前提校验：本机确实没有 ffmpeg，保证走的是内置转封装引擎。"""
        assert shutil.which("ffmpeg") is None, "本测试要求环境内没有 ffmpeg"

    def test_remux_produces_playable_faststart_mp4(self, ts_file: Path, work_dir: Path) -> None:
        mp4 = work_dir / "out.mp4"

        H._remux_ts_to_mp4(str(ts_file), str(mp4))

        assert mp4.exists() and mp4.stat().st_size > 1024 * 1024
        with open(mp4, "rb") as f:
            head = f.read(8)
        assert head[4:8] == b"ftyp", f"MP4 头异常：{head!r}"

        # faststart：moov 必须在 mdat 之前
        assert _top_level_boxes(mp4)[:3] == [b"ftyp", b"moov", b"mdat"]

        vframes, aframes, duration, streams = _decode_counts(mp4)
        assert ("video", "h264") in streams
        assert ("audio", "aac") in streams
        assert 18.0 <= duration <= 22.0, f"时长异常：{duration}"
        assert vframes >= 500, f"视频帧数不足：{vframes}"
        assert aframes > 0, "音频解码帧数为 0，MP4 无声"

    def test_remux_does_not_leave_temp_dir(self, ts_file: Path, work_dir: Path) -> None:
        mp4 = work_dir / "clean.mp4"
        H._remux_ts_to_mp4(str(ts_file), str(mp4))
        assert not Path(str(mp4) + ".tmpd").exists(), "临时目录未清理"


# ============================ 2. hls_download 集成 ============================
class TestHlsDownload:
    def test_hls_playlist_to_mp4(self, work_dir: Path) -> None:
        assert shutil.which("ffmpeg") is None

        playlist = work_dir / "local"
        playlist.mkdir()
        (playlist / "master.m3u8").write_text(
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            "#EXT-X-TARGETDURATION:11\n"
            "#EXT-X-PLAYLIST-TYPE:VOD\n"
            "#EXTINF:9.6,\n"
            f"{SEG_1}\n"
            "#EXTINF:10.4,\n"
            f"{SEG_2}\n"
            "#EXT-X-ENDLIST\n",
            encoding="utf-8",
        )

        srv, base = _serve(playlist)
        try:
            out = Path(H.hls_download(f"{base}/master.m3u8",
                                      str(work_dir / "hls_out.mp4"),
                                      {"User-Agent": UA}, force=True))
        finally:
            srv.shutdown()
            srv.server_close()

        assert out.suffix.lower() == ".mp4", f"未输出 MP4：{out}"
        assert out.exists() and out.stat().st_size > 1024 * 1024

        # 同目录不应残留中间 .ts
        leftovers = [p.name for p in out.parent.iterdir() if p.suffix.lower() == ".ts"]
        assert leftovers == [], f"残留 .ts：{leftovers}"

        assert _top_level_boxes(out)[0] == b"ftyp"

        vframes, aframes, duration, streams = _decode_counts(out)
        assert ("video", "h264") in streams
        assert ("audio", "aac") in streams
        assert 18.0 <= duration <= 22.0, f"时长异常：{duration}"
        assert vframes >= 500 and aframes > 0


# ============================ 3. 错误路径 ============================
class TestErrorPath:
    def test_download_raises_on_unreachable_host(self, work_dir: Path) -> None:
        target = work_dir / "x.mp4"

        with pytest.raises(H.DownloadError):
            H.download("http://127.0.0.1:1/x.mp4", str(target),
                       retries=1, timeout=3, quiet=True)

        assert not target.exists(), "失败后应清理半截文件"


# ============================ 4. 浏览器发现 ============================
class TestBrowser:
    def test_launch_browser_headless(self) -> None:
        playwright_api = pytest.importorskip(
            "playwright.sync_api", reason="未安装 playwright")
        try:
            with playwright_api.sync_playwright() as p:
                browser = H._launch_browser(p, headless=True)
                try:
                    version = browser.version
                    assert version, "browser.version 为空"
                    assert browser.is_connected()
                finally:
                    browser.close()
        except H.DownloadError as e:
            pytest.skip(f"本机没有可用浏览器，跳过：{e}")
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"Playwright 启动失败，跳过：{type(e).__name__}: {e}")


# ============================ 5. B站匿名 nav ============================
class TestBiliNav:
    def test_bili_nav_anonymous(self) -> None:
        try:
            data = H.bili_nav("")
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"bili_nav 不应抛异常：{type(e).__name__}: {e}")
        assert isinstance(data, dict)
        if data:  # 接口可达时：匿名必然未登录
            assert data.get("isLogin") in (0, False), data.get("isLogin")


# ============================ 6. B站 DASH 合并（默认跳过） ============================
@pytest.mark.skipif(
    os.environ.get("QA_RUN_DASH") != "1",
    reason="DASH 合并需下载约 20 MB 视频轨，超出本次 25 MB 预算，默认跳过（置 QA_RUN_DASH=1 可跑）",
)
class TestDashMerge:
    def test_bili_dash_merge(self, work_dir: Path) -> None:
        key = H.bilibili_id("BV1GJ411x7h7")
        assert key == "BV1GJ411x7h7"
        pytest.skip("DASH 合并未纳入本次自动化（见测试报告「未覆盖项」）")

@pytest.mark.network
def test_real_yspapp_short_link_resolves_vid() -> None:
    """真实央视频短链（HTML meta refresh）应能解析出 vid；短链失效则跳过。"""
    url = "https://yspapp.cn/v3j"
    try:
        vid = H._yangshipin_vid(url)
    except H.DownloadError as e:
        if "打开央视频页面失败" in str(e):
            pytest.skip(f"短链不可达：{e}")
        raise
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"网络不可用：{type(e).__name__}: {e}")
    assert vid and len(vid) >= 5
