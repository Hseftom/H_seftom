# -*- coding: utf-8 -*-
"""HLS 各分支的离线自动化测试（v2.4.3）。

覆盖之前只有人工验证的路径：
    - AES-128 分片解密
    - EXT-X-BYTERANGE（显式 offset / 省略 offset 续接）
    - fMP4 + EXT-X-MAP → 标准 MP4
    - EXT-X-MEDIA 独立音频轨下载与合并
    - DASH 式音视频轨合并（_merge_mp4_tracks）
    - fMP4 分片时长补全（_fix_frag_durations）

所有素材在临时目录生成或由 PyAV 现场编码，不依赖外网、不产生大文件。
"""

from __future__ import annotations

import functools
import http.server
import struct
import threading
from pathlib import Path

import pytest

import H_seftom as H

av = pytest.importorskip("av", reason="需要 PyAV 生成/校验测试素材")


# ============================ 基础设施 ============================
class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args, **kwargs) -> None:  # noqa: D102
        pass

    def do_GET(self) -> None:  # noqa: D102
        """SimpleHTTPRequestHandler 不认 Range，这里补上 206 分片响应。"""
        import os
        import re
        path = self.translate_path(self.path)
        rng = self.headers.get("Range") or ""
        if os.path.isfile(path) and rng.startswith("bytes="):
            data = open(path, "rb").read()
            m = re.match(r"bytes=(\d+)-(\d*)", rng)
            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else len(data) - 1
                chunk = data[start:end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
        return super().do_GET()


@pytest.fixture(autouse=True)
def _direct_localhost(monkeypatch):
    """本地 HTTP 不走系统代理，避免 127.0.0.1 被代理吞掉。"""
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


@pytest.fixture
def serve():
    servers = []

    def start(directory: Path) -> str:
        handler = functools.partial(_QuietHandler, directory=str(directory))
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    yield start
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def _top_boxes(path: str | Path) -> list[bytes]:
    out: list[bytes] = []
    total = Path(path).stat().st_size
    with open(path, "rb") as f:
        off = 0
        while off + 8 <= total:
            f.seek(off)
            hdr = f.read(8)
            size = struct.unpack(">I", hdr[:4])[0]
            out.append(hdr[4:8])
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]
            if size < 8:
                break
            off += size
    return out


# ============================ 素材生成 ============================
def _make_fmp4(path: Path, kind: str, seconds: float = 1.0) -> Path:
    """PyAV 现场编码一个 fMP4（moof 分片）文件。"""
    c = av.open(str(path), "w", format="mp4",
                options={"movflags": "frag_keyframe+empty_moov+default_base_moof"})
    if kind == "video":
        st = c.add_stream("libx264", rate=10)
        st.width, st.height, st.pix_fmt = 160, 120, "yuv420p"
        st.options = {"preset": "ultrafast", "g": "5", "crf": "30"}
        for i in range(int(seconds * 10)):
            frame = av.VideoFrame(160, 120, "yuv420p")
            for plane, val in zip(frame.planes, (16, 128, 128)):
                plane.update(bytes([val]) * plane.buffer_size)
            frame.pts = i
            for pkt in st.encode(frame):
                c.mux(pkt)
        for pkt in st.encode(None):
            c.mux(pkt)
    else:
        st = c.add_stream("aac", rate=44100)
        st.bit_rate, st.layout = 64000, "stereo"
        for i in range(int(44100 * seconds / 1024)):
            frame = av.AudioFrame(format="fltp", layout="stereo", samples=1024)
            frame.sample_rate = 44100
            for plane in frame.planes:
                plane.update(bytes(plane.buffer_size))
            frame.pts = i * 1024
            for pkt in st.encode(frame):
                c.mux(pkt)
        for pkt in st.encode(None):
            c.mux(pkt)
    c.close()
    return path


def _split_fmp4(src: Path, out_dir: Path, prefix: str) -> tuple[Path, list[Path]]:
    """把 fMP4 拆成 init（ftyp+moov）与 moof+mdat 分片。"""
    data = src.read_bytes()
    offs: list[int] = []
    i = 0
    while i + 8 <= len(data):
        size = int.from_bytes(data[i:i + 4], "big")
        typ = data[i + 4:i + 8]
        if typ == b"moof":
            offs.append(i)
        if size < 8:
            break
        i += size
    assert offs, "PyAV 没有生成 moof 分片"
    init = out_dir / f"{prefix}-init.mp4"
    init.write_bytes(data[:offs[0]])
    segs: list[Path] = []
    for k, start in enumerate(offs):
        end = offs[k + 1] if k + 1 < len(offs) else len(data)
        p = out_dir / f"{prefix}-{k}.m4s"
        p.write_bytes(data[start:end])
        segs.append(p)
    return init, segs


def _media_playlist(init_name: str, seg_names: list[str], dur: float = 0.5) -> str:
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", f'#EXT-X-MAP:URI="{init_name}"']
    for name in seg_names:
        lines += [f"#EXTINF:{dur},", name]
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


# ============================ 用例 ============================
def test_aes128_segments_are_decrypted(tmp_path: Path, serve) -> None:
    AES = pytest.importorskip("Crypto.Cipher.AES", reason="AES 测试需要 pycryptodome")
    key = bytes(range(16))
    iv = bytes(range(16, 32))
    plain = b"HELLO-HLS-AES" * 200
    pad = 16 - len(plain) % 16
    plain += bytes([pad]) * pad
    enc = AES.new(key, AES.MODE_CBC, iv).encrypt(plain)

    site = tmp_path / "aes"
    site.mkdir()
    (site / "key.bin").write_bytes(key)
    (site / "seg.ts").write_bytes(enc)
    (site / "index.m3u8").write_text(
        "#EXTM3U\n"
        f'#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x{iv.hex()}\n'
        "#EXTINF:1,\nseg.ts\n#EXT-X-ENDLIST\n",
        encoding="utf-8",
    )

    base = serve(site)
    out = H.hls_download(f"{base}/index.m3u8", str(tmp_path / "out.mp4"),
                         {"User-Agent": "test"}, force=True)
    # 假数据不是合法 TS，转封装会失败并保留 .ts —— 正好用来校验解密后的原始字节
    assert out.endswith(".ts")
    assert Path(out).read_bytes() == plain


def test_byterange_offsets_and_implicit_continue(tmp_path: Path, serve) -> None:
    part_a, part_b, part_c = b"A" * 100, b"B" * 120, b"C" * 80
    site = tmp_path / "range"
    site.mkdir()
    (site / "main.bin").write_bytes(part_a + part_b + part_c)
    (site / "index.m3u8").write_text(
        "#EXTM3U\n"
        "#EXTINF:1,\n#EXT-X-BYTERANGE:100@0\nmain.bin\n"
        "#EXTINF:1,\n#EXT-X-BYTERANGE:120@100\nmain.bin\n"
        "#EXTINF:1,\n#EXT-X-BYTERANGE:80\nmain.bin\n"  # 省略 offset：接上一段末尾
        "#EXT-X-ENDLIST\n",
        encoding="utf-8",
    )

    base = serve(site)
    out = H.hls_download(f"{base}/index.m3u8", str(tmp_path / "out.mp4"),
                         {"User-Agent": "test"}, force=True)
    assert out.endswith(".ts")
    assert Path(out).read_bytes() == part_a + part_b + part_c


def test_fmp4_ext_x_map_becomes_standard_mp4(tmp_path: Path, serve) -> None:
    site = tmp_path / "fmp4"
    site.mkdir()
    raw = _make_fmp4(tmp_path / "v.mp4", "video", 1.0)
    init, segs = _split_fmp4(raw, site, "v")
    (site / "index.m3u8").write_text(
        _media_playlist(init.name, [s.name for s in segs]), encoding="utf-8")

    base = serve(site)
    out = H.hls_download(f"{base}/index.m3u8", str(tmp_path / "out.mp4"),
                         {"User-Agent": "test"}, force=True)

    assert out.endswith(".mp4")
    assert _top_boxes(out)[:3] == [b"ftyp", b"moov", b"mdat"]  # faststart
    c = av.open(out)
    video = c.streams.video[0]
    assert video.codec_context.name == "h264"
    assert 0.8 <= float(video.duration * video.time_base) <= 1.3
    assert sum(1 for _ in c.decode(video=0)) >= 8


def test_separate_audio_rendition_is_downloaded_and_merged(tmp_path: Path, serve) -> None:
    site = tmp_path / "av"
    site.mkdir()
    vraw = _make_fmp4(tmp_path / "v.mp4", "video", 1.0)
    araw = _make_fmp4(tmp_path / "a.mp4", "audio", 1.0)
    vinit, vsegs = _split_fmp4(vraw, site, "v")
    ainit, asegs = _split_fmp4(araw, site, "a")

    (site / "video.m3u8").write_text(
        _media_playlist(vinit.name, [s.name for s in vsegs]), encoding="utf-8")
    (site / "audio.m3u8").write_text(
        _media_playlist(ainit.name, [s.name for s in asegs]), encoding="utf-8")
    (site / "master.m3u8").write_text(
        "#EXTM3U\n#EXT-X-VERSION:7\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",DEFAULT=YES,NAME="a",URI="audio.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=200000,AUDIO="aud"\nvideo.m3u8\n',
        encoding="utf-8",
    )

    base = serve(site)
    out = H.hls_download(f"{base}/master.m3u8", str(tmp_path / "out.mp4"),
                         {"User-Agent": "test"}, force=True)

    assert out.endswith(".mp4")
    assert not (tmp_path / "out.audio.mp4").exists(), "中间音轨文件应被清理"
    c = av.open(out)
    kinds = {s.type for s in c.streams}
    assert {"video", "audio"} <= kinds
    for s in c.streams:
        assert 0.8 <= float(s.duration * s.time_base) <= 1.6
    assert sum(1 for _ in c.decode(video=0)) >= 8


def test_merge_mp4_tracks_combines_video_and_audio(tmp_path: Path) -> None:
    vmp4 = H._remux_mp4_file(str(_make_fmp4(tmp_path / "v.mp4", "video", 1.0)),
                             str(tmp_path / "v-only.mp4"))
    amp4 = H._remux_mp4_file(str(_make_fmp4(tmp_path / "a.mp4", "audio", 1.0)),
                             str(tmp_path / "a-only.mp4"))
    merged = H._merge_mp4_tracks(vmp4, amp4, str(tmp_path / "merged.mp4"))

    c = av.open(merged)
    assert {s.type for s in c.streams} >= {"video", "audio"}
    assert _top_boxes(merged)[:3] == [b"ftyp", b"moov", b"mdat"]


def test_fix_frag_durations_uses_tfdt_delta() -> None:
    frags = [
        {"tfdt": 0, "samples": [(0, 10, 0, 0, True)] * 60},
        {"tfdt": 60000, "samples": [(0, 10, 0, 0, True)] * 60},
    ]
    out = H._fix_frag_durations(frags)
    assert len(out) == 120
    assert sum(x[2] for x in out[:60]) == 60000
    # 最后一段没有下一段 tfdt，用上一段帧长推算
    assert sum(x[2] for x in out[60:]) == 60000
