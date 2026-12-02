# -*- coding: utf-8 -*-
"""coldspan-08 三个 f08 失败测共用的常量与 HTTP 客户端构造。

放在 tests/ 目录下，由各测试文件把本目录插入 sys.path 后以
``import cs08_support`` 导入，避免依赖 ``tests`` 包路径与 pytest 启动方式。
"""
from __future__ import annotations

import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

BAMI = "BOX-巴苗托11"      # 巴苗托11：低峰，峰值 6.2/5.8 < 门槛 8.0
BAMI_OK = "BOX-巴苗托12"   # 巴苗托12：达峰，峰值 9.6 >= 门槛 8.0
LOW_PEAK = 6.2
LOW_PEAK_2 = 5.8
THRESHOLD = 8.0
HIGH_PEAK = 9.6


def make_test_client(cs08):
    """在已 patch 的临时库上构造 Litestar 测试客户端（用于 HTTP 层验收）。"""
    from litestar.testing import TestClient

    import main

    return TestClient(main.app)
