# -*- coding: utf-8 -*-
"""H_seftom v2.4.3 单元测试（无网络 / 纯逻辑）。

覆盖：版本与导入、来源判定、作品 ID 解析、文件名与体积工具、
H.264 SPS 宽高解析、ADTS 分帧、MP4 box 组装。
"""

from __future__ import annotations

import struct
import subprocess
import sys

import pytest

import H_seftom as H

# 一段真实的 H.264 SPS（来自 1280x720 / High profile 测试流），用于验证宽高解析
SPS_1280x720 = bytes.fromhex("6764001facd9805005bb0110000003001000000780f18319a0")


# ============================ 模块元信息 ============================
class TestModuleMeta:
    def test_version_is_2_4(self) -> None:
        assert H.__version__ == "2.4.3"

    def test_import_has_no_side_effect(self, project_root) -> None:
        """导入模块不应执行下载、不应产生输出（与 `python H_seftom.py` 主流程解耦）。"""
        proc = subprocess.run(
            [sys.executable, "-c",
             "import H_seftom as H; print(H.__version__)"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(project_root),
            timeout=60,
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "2.4.3"
        # 导入期不应打印进度/提示
        assert proc.stderr == ""

    def test_handlers_table(self) -> None:
        assert set(H.HANDLERS) == {
            "yangshipin", "weixin", "bilibili", "kuaishou", "douyin", "generic", "ytdlp"
        }
        for name, fn in H.HANDLERS.items():
            assert callable(fn), name


# ============================ detect_source ============================
class TestDetectSource:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("https://www.bilibili.com/video/BV1GJ411x7h7", "bilibili"),
            ("BV1GJ411x7h7", "bilibili"),
            ("https://b23.tv/abcdefg", "bilibili"),
            ("7.88 复制打开抖音，看看这个视频 https://v.douyin.com/iRNBho6u/", "douyin"),
            ("7123456789012345678", "douyin"),
            ("https://www.douyin.com/video/7123456789012345678", "douyin"),
            ("https://www.kuaishou.com/short-video/3x9d8f7g6h5j4k3", "kuaishou"),
            ("https://v.m.chenzhongtech.com/fw/photo/3xabc123def4567", "kuaishou"),
            ("https://m.yangshipin.cn/video?type=0&vid=abc123", "yangshipin"),
            ("https://mp.weixin.qq.com/s/abcdefg", "weixin"),
            ("https://example.com/video/1", "generic"),
        ],
    )
    def test_source_detected(self, text: str, expected: str) -> None:
        src, why, canon = H.detect_source(text)
        assert src == expected, f"{text!r} -> {src}（依据：{why}）"
        assert why, "判定依据不应为空"

    def test_plain_bv_id_kept_as_canonical(self) -> None:
        src, _, canon = H.detect_source("BV1GJ411x7h7")
        assert (src, canon) == ("bilibili", "BV1GJ411x7h7")

    def test_no_link_returns_none(self) -> None:
        src, why, canon = H.detect_source("这里没有任何链接的一段普通文字")
        assert src is None
        assert canon == ""
        assert why

    def test_empty_input(self) -> None:
        assert H.detect_source("") == (None, "输入为空", "")
        assert H.detect_source("   ") == (None, "输入为空", "")

    @pytest.mark.parametrize(
        "text",
        [
            "https://yspapp.cn/xxxx",
            "https://yspapp.cn/1XyZ",
            "https://www.yspapp.cn/xxxx",
            "分享给你 https://yspapp.cn/xxxx 看看",
        ],
    )
    def test_yspapp_short_link_is_yangshipin(self, text: str) -> None:
        """央视频官方短链域名 yspapp.cn 必须判为 yangshipin（v2.4 修复）。"""
        src, why, canon = H.detect_source(text)
        assert src == "yangshipin", f"{text!r} -> {src}（依据：{why}）"
        assert "yspapp.cn" in canon
        assert "yspapp.cn" in why


# ============================ 作品 ID 解析 ============================
class TestIdParsers:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("https://www.bilibili.com/video/BV1GJ411x7h7", "BV1GJ411x7h7"),
            ("BV1GJ411x7h7", "BV1GJ411x7h7"),
            ("https://www.bilibili.com/video/av170001", "av170001"),
            ("av170001", "av170001"),
            ("https://example.com/nothing", None),
        ],
    )
    def test_bilibili_id(self, text: str, expected: str | None) -> None:
        assert H.bilibili_id(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("7123456789012345678", "7123456789012345678"),
            ("  7123456789012345678\n", "7123456789012345678"),
            ("https://www.douyin.com/video/7123456789012345678", "7123456789012345678"),
            ("https://www.douyin.com/discover?modal_id=7123456789012345678",
             "7123456789012345678"),
            ("没有作品 ID 的文本", None),
        ],
    )
    def test_douyin_id(self, text: str, expected: str | None) -> None:
        assert H.douyin_id(text) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("https://www.kuaishou.com/short-video/3x9d8f7g6h5j4k3", "3x9d8f7g6h5j4k3"),
            ("https://v.m.chenzhongtech.com/fw/photo/3xabc123def4567", "3xabc123def4567"),
            ("https://www.kuaishou.com/photo/x?photoId=3xabc123def4567", "3xabc123def4567"),
            ("https://www.kuaishou.com/about", None),
        ],
    )
    def test_kuaishou_id(self, text: str, expected: str | None) -> None:
        """三种 photoId 形态：short-video/、fw/photo/、photoId=。"""
        assert H.kuaishou_id(text) == expected


# ============================ 通用工具 ============================
class TestYangshipinVid:
    """央视频短链解析：URL → 重定向 → 落地页 HTML 三级兜底。"""

    class _Resp:
        def __init__(self, text: str) -> None:
            self._text = text

        def read(self) -> bytes:
            return self._text.encode("utf-8")

    def test_vid_from_url(self) -> None:
        assert H._yangshipin_vid("https://m.yangshipin.cn/video?vid=abc123") == "abc123"

    def test_vid_from_redirect(self, monkeypatch) -> None:
        monkeypatch.setattr(H, "follow_redirect",
                            lambda *a, **k: "https://m.yangshipin.cn/video?vid=xyz789")
        assert H._yangshipin_vid("https://yspapp.cn/1XyZ") == "xyz789"

    def test_vid_from_html(self, monkeypatch) -> None:
        monkeypatch.setattr(H, "follow_redirect",
                            lambda *a, **k: "https://m.yangshipin.cn/portrait_video")
        monkeypatch.setattr(H, "http_get",
                            lambda *a, **k: self._Resp('<script>var vid="html123";</script>'))
        assert H._yangshipin_vid("https://yspapp.cn/abc") == "html123"

    def test_no_vid_raises(self, monkeypatch) -> None:
        monkeypatch.setattr(H, "follow_redirect",
                            lambda *a, **k: "https://m.yangshipin.cn/portrait_video")
        monkeypatch.setattr(H, "http_get", lambda *a, **k: self._Resp("<html>no id</html>"))
        with pytest.raises(H.DownloadError):
            H._yangshipin_vid("https://yspapp.cn/abc")


    def test_browser_fallback_when_html_has_no_vid(self, monkeypatch) -> None:
        """落地页纯 JS 渲染时，应交给无头浏览器再捞一次。"""
        monkeypatch.setattr(H, "follow_redirect",
                            lambda *a, **k: "https://m.yangshipin.cn/portrait_video")
        monkeypatch.setattr(H, "http_get", lambda *a, **k: self._Resp("<html>js only</html>"))
        monkeypatch.setattr(H, "_yangshipin_vid_via_browser", lambda u: "js999")
        assert H._yangshipin_vid("https://yspapp.cn/abc") == "js999"

class TestUtils:
    @pytest.mark.parametrize(
        "illegal",
        [":", "*", "?", '"', "<", ">", "|", "/", "\\", "\r", "\n", "\t"],
    )
    def test_sanitize_removes_illegal_chars(self, illegal: str) -> None:
        out = H.sanitize(f"a{illegal}b")
        assert illegal not in out
        assert out == "a_b"

    def test_sanitize_length_limit(self) -> None:
        out = H.sanitize("视" * 500)
        assert len(out) == 100

    def test_sanitize_custom_limit(self) -> None:
        assert len(H.sanitize("x" * 300, limit=20)) == 20

    def test_sanitize_empty_falls_back(self) -> None:
        assert H.sanitize("") == "video"
        assert H.sanitize("   ") == "video"
        assert H.sanitize(None) == "video"

    def test_sanitize_strips_trailing_dots_and_spaces(self) -> None:
        assert H.sanitize("  name.  ") == "name"

    def test_unique_path_no_conflict(self, work_dir) -> None:
        target = str(work_dir / "v.mp4")
        assert H.unique_path(target) == target

    def test_unique_path_appends_counter(self, work_dir) -> None:
        target = work_dir / "v.mp4"
        target.write_bytes(b"x")
        second = H.unique_path(str(target))
        assert second == str(work_dir / "v (2).mp4")

        # 再占一个，应递增到 (3)
        with open(second, "wb") as f:
            f.write(b"x")
        assert H.unique_path(str(target)) == str(work_dir / "v (3).mp4")

    @pytest.mark.parametrize(
        ("size", "expected"),
        [
            (0, "0.0 MB"),
            (1023, "0.0 MB"),
            (1024, "0.0 MB"),
            (int(1.5 * 1024 * 1024), "1.5 MB"),
            (1 << 30, "1.00 GB"),
            (int(2.5 * (1 << 30)), "2.50 GB"),
        ],
    )
    def test_fmt_size(self, size: int, expected: str) -> None:
        assert H.fmt_size(size) == expected


# ============================ SPS 宽高解析 ============================
class TestSpsDimensions:
    def test_real_1280x720_sps(self) -> None:
        assert H._sps_dimensions(SPS_1280x720) == (1280, 720)

    @pytest.mark.parametrize(
        "bad",
        [b"", b"\xff", b"\xff\xff", b"\x00" * 4, b"\x67\x00", bytes(range(8))],
    )
    def test_invalid_input_returns_zero(self, bad: bytes) -> None:
        """非法 SPS 不得抛异常，统一返回 (0, 0)。"""
        assert H._sps_dimensions(bad) == (0, 0)


# ============================ ADTS 分帧 ============================
def _adts_frame(payload: bytes, profile: int = 1, sfi: int = 4, chan: int = 2) -> bytes:
    """按 ADTS（MPEG-4，protection_absent=1）规则拼一帧。"""
    flen = len(payload) + 7
    hdr = bytearray(7)
    hdr[0] = 0xFF
    hdr[1] = 0xF1  # MPEG-4 + layer 00 + protection_absent
    hdr[2] = ((profile & 0x3) << 6) | ((sfi & 0xF) << 2) | ((chan >> 2) & 0x1)
    hdr[3] = ((chan & 0x3) << 6) | ((flen >> 11) & 0x3)
    hdr[4] = (flen >> 3) & 0xFF
    hdr[5] = ((flen & 0x7) << 5) | 0x1F
    hdr[6] = 0xFC
    return bytes(hdr) + payload


class TestAdtsFrames:
    def test_split_three_frames(self) -> None:
        payloads = [b"\x11" * 10, b"\x22" * 20, b"\x33" * 30]
        es = b"".join(_adts_frame(p) for p in payloads)

        frames = list(H._adts_frames(es))

        assert len(frames) == 3
        assert [raw for _, _, _, raw in frames] == payloads
        for profile, sfi, chan, _ in frames:
            assert (profile, sfi, chan) == (1, 4, 2)

    def test_profile_sfi_channel_variants(self) -> None:
        es = _adts_frame(b"\xAA" * 8, profile=2, sfi=3, chan=6)
        frames = list(H._adts_frames(es))
        assert len(frames) == 1
        assert frames[0][:3] == (2, 3, 6)

    def test_garbage_prefix_is_skipped(self) -> None:
        es = b"\x00\x01\x02" + _adts_frame(b"\x55" * 12)
        frames = list(H._adts_frames(es))
        assert len(frames) == 1
        assert frames[0][3] == b"\x55" * 12

    def test_truncated_tail_does_not_raise(self) -> None:
        es = _adts_frame(b"\x77" * 16) + b"\xff\xf1\x50"
        frames = list(H._adts_frames(es))
        assert len(frames) == 1

    def test_empty_input(self) -> None:
        assert list(H._adts_frames(b"")) == []


# ============================ MP4 box ============================
class TestMp4Box:
    def test_box_layout(self) -> None:
        box = H._mp4_box(b"ftyp", b"1234")
        assert len(box) == 12
        assert struct.unpack(">I", box[:4])[0] == 12
        assert box[4:8] == b"ftyp"
        assert box[8:] == b"1234"

    def test_box_without_payload(self) -> None:
        box = H._mp4_box(b"free")
        assert box == b"\x00\x00\x00\x08free"

    def test_full_box_prepends_version_flags(self) -> None:
        box = H._mp4_full(b"stts", 1, 0x000102, b"\xde\xad")
        assert box[4:8] == b"stts"
        assert box[8:12] == b"\x01\x00\x01\x02"
        assert box[12:] == b"\xde\xad"
        assert struct.unpack(">I", box[:4])[0] == len(box)


# ============================ 抖音直链选择 ============================
class TestDouyinPickBest:
    def test_extracts_desc_and_author(self) -> None:
        detail = {
            "desc": "  标题  ",
            "author": {"nickname": "作者"},
            "video": {"play_addr": {"url_list": ["https://cdn/a.mp4"]}},
        }
        url, desc, author = H._douyin_pick_best(detail)
        assert url == "https://cdn/a.mp4"
        assert desc == "标题"
        assert author == "作者"

    def test_bytevc_tracks_are_filtered(self) -> None:
        """bytevc1/bytevc2 是字节自研 h265/vvc，普通播放器打不开，必须被过滤掉。"""
        detail = {
            "video": {
                "bit_rate": [
                    {"bit_rate": 9000,
                     "play_addr": {"url_list": ["https://cdn/h265.mp4"],
                                   "url_key": "bytevc1_4k"}},
                ],
            },
        }
        assert H._douyin_pick_best(detail)[0] is None

    def test_empty_detail_returns_none(self) -> None:
        assert H._douyin_pick_best({})[0] is None

    def test_prefers_highest_bitrate(self) -> None:
        """v2.4 修复：最高码率的 H.264 直链必须优先于 play_addr（默认 720P）。"""
        detail = {
            "video": {
                "play_addr": {"url_list": ["https://cdn/low_720.mp4"]},
                "bit_rate": [
                    {"bit_rate": 2000,
                     "play_addr": {"url_list": ["https://cdn/mid_1080.mp4"],
                                   "url_key": "normal"}},
                    {"bit_rate": 5000,
                     "play_addr": {"url_list": ["https://cdn/high_4k.mp4"],
                                   "url_key": "normal"}},
                ],
            },
        }
        url, desc, author = H._douyin_pick_best(detail)
        assert url == "https://cdn/high_4k.mp4"
        assert (desc, author) == ("", "")

    def test_highest_bitrate_skips_bytevc_and_picks_next_h264(self) -> None:
        """最高码率档是 bytevc（h265/vvc）时必须跳过，取次高的 H.264 档。"""
        detail = {
            "video": {
                "play_addr": {"url_list": ["https://cdn/low_720.mp4"]},
                "bit_rate": [
                    {"bit_rate": 9000,
                     "play_addr": {"url_list": ["https://cdn/h265_4k.mp4"],
                                   "url_key": "bytevc1_4k"}},
                    {"bit_rate": 5000,
                     "play_addr": {"url_list": ["https://cdn/high_4k.mp4"],
                                   "url_key": "normal"}},
                ],
            },
        }
        assert H._douyin_pick_best(detail)[0] == "https://cdn/high_4k.mp4"

    def test_only_bytevc_tracks_fall_back_to_play_addr(self) -> None:
        """bit_rate 全是 bytevc 不可用时，退回 play_addr（兜底优先于 download_addr）。"""
        detail = {
            "video": {
                "play_addr": {"url_list": ["https://cdn/low_720.mp4"]},
                "download_addr": {"url_list": ["https://cdn/dl_720.mp4"]},
                "bit_rate": [
                    {"bit_rate": 9000,
                     "play_addr": {"url_list": ["https://cdn/h265_4k.mp4"],
                                   "url_key": "bytevc1_4k"}},
                    {"bit_rate": 8000,
                     "play_addr": {"url_list": ["https://cdn/h266_4k.mp4"],
                                   "url_key": "bytevc2_4k"}},
                ],
            },
        }
        assert H._douyin_pick_best(detail)[0] == "https://cdn/low_720.mp4"

    def test_dedup_when_play_addr_equals_best_bitrate(self) -> None:
        """play_addr 与最高码率直链相同时，去重后仍应返回该链接本身。"""
        same = "https://cdn/same_4k.mp4"
        detail = {
            "video": {
                "play_addr": {"url_list": [same]},
                "download_addr": {"url_list": [same]},
                "bit_rate": [
                    {"bit_rate": 5000,
                     "play_addr": {"url_list": [same], "url_key": "normal"}},
                ],
            },
        }
        url, _, _ = H._douyin_pick_best(detail)
        assert url == same


# ============================ CLI 冒烟 ============================
    def test_is_bytevc1_flag_is_skipped(self) -> None:
        detail = {"video": {"bit_rate": [
            {"bit_rate": 9000, "is_bytevc1": 1,
             "play_addr": {"url_key": "v0", "url_list": ["https://cdn/hevc.mp4"]}},
            {"bit_rate": 4000,
             "play_addr": {"url_key": "v0", "url_list": ["https://cdn/h264.mp4"]}},
        ]}}
        url, _, _ = H._douyin_pick_best(detail)
        assert url == "https://cdn/h264.mp4"

    def test_is_h265_flag_is_skipped(self) -> None:
        detail = {"video": {"bit_rate": [
            {"bit_rate": 9000, "is_h265": 1,
             "play_addr": {"url_key": "normal", "url_list": ["https://cdn/h265.mp4"]}},
            {"bit_rate": 3000,
             "play_addr": {"url_key": "normal", "url_list": ["https://cdn/h264.mp4"]}},
        ]}}
        url, _, _ = H._douyin_pick_best(detail)
        assert url == "https://cdn/h264.mp4"

class TestCliSmoke:
    def test_version_flag(self, run_cli) -> None:
        proc = run_cli("--version")
        assert proc.returncode == 0
        assert "2.4.3" in (proc.stdout or "")

    def test_detect_flag_does_not_download(self, run_cli, work_dir) -> None:
        proc = run_cli("https://www.bilibili.com/video/BV1GJ411x7h7",
                       "--detect", "-o", str(work_dir))
        assert proc.returncode == 0, proc.stderr
        out = proc.stdout or ""
        assert "来源" in out
        assert "bilibili" in out.lower() or "B站" in out
        # detect 模式不应落盘
        assert list(work_dir.iterdir()) == []

    def test_no_args_prints_help(self, run_cli) -> None:
        proc = run_cli()
        assert proc.returncode == 2
        assert "usage" in (proc.stdout or "").lower()
