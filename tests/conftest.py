# -*- coding: utf-8 -*-
"""pytest 公共配置。

职责：
1. 把项目根目录加入 sys.path，保证 `import H_seftom` 生效；
2. 注册 `network` marker（避免 PytestUnknownMarkWarning）；
3. 提供公用 fixture：项目根目录、每个用例独立的临时工作目录、CLI 运行 helper。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def pytest_configure(config: pytest.Config) -> None:
    """注册自定义 marker，使 -m network / -m "not network" 可用。"""
    config.addinivalue_line(
        "markers",
        "network: 需要访问公网或起本地 HTTP 服务的集成测试（网络不可用时 skip）",
    )


@pytest.fixture(scope="session")
def project_root() -> Path:
    """项目根目录（H_seftom.py 所在目录）。"""
    return PROJECT_ROOT


@pytest.fixture()
def work_dir(tmp_path: Path) -> Path:
    """每个用例独享的临时工作目录，避免污染项目目录。"""
    d = tmp_path / "work"
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture()
def run_cli(project_root: Path):
    """运行 CLI 的 helper：返回 subprocess.CompletedProcess。

    统一设置 PYTHONIOENCODING=utf-8 / PYTHONUTF8=1，避免 Windows 下
    中文输出导致 UnicodeDecodeError。
    """

    def _run(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        return subprocess.run(
            [sys.executable, str(project_root / "H_seftom.py"), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=str(project_root),
            timeout=timeout,
        )

    return _run
