"""重建单文件发行版 H_seftom.pyz。

用法：
    python make_pyz.py

会把 H_seftom.py 作为 __main__.py，并连同 yt-dlp 一起压进 H_seftom.pyz。
yt-dlp 来源优先级：本目录 vendor/yt_dlp > 当前 Python 环境已安装的 yt-dlp。
"""

import os
import shutil
import sys
import zipapp

HERE = os.path.dirname(os.path.abspath(__file__))
STAGE = os.path.join(HERE, "_build")
ENTRY = "H_seftom.py"
TARGET = "H_seftom.pyz"


def find_ytdlp() -> str:
    vendor = os.path.join(HERE, "vendor", "yt_dlp")
    if os.path.isdir(vendor):
        return vendor
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        sys.exit("未找到 yt-dlp：请先 pip install yt-dlp，或把 yt_dlp 放到 vendor/ 下")
    return os.path.dirname(yt_dlp.__file__)


def main() -> None:
    if not os.path.exists(os.path.join(HERE, ENTRY)):
        sys.exit(f"缺少 {ENTRY}")
    src = find_ytdlp()
    shutil.rmtree(STAGE, ignore_errors=True)
    os.makedirs(STAGE)
    shutil.copy(os.path.join(HERE, ENTRY), os.path.join(STAGE, "__main__.py"))
    shutil.copytree(
        src, os.path.join(STAGE, "yt_dlp"),
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", "test", "devscripts"),
    )
    out = os.path.join(HERE, TARGET)
    if os.path.exists(out):
        os.remove(out)
    zipapp.create_archive(STAGE, out, interpreter=None, compressed=True)
    shutil.rmtree(STAGE, ignore_errors=True)
    print(f"已生成 {TARGET}（{os.path.getsize(out) / 1048576:.1f} MB）")
    print(f"yt-dlp 取自：{src}")


if __name__ == "__main__":
    main()
