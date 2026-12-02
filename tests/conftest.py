# -*- coding: utf-8 -*-
"""coldspan-08 峰门槛未达仍关事件 · 共享夹具。

三个失败测文件（test_cs_f08_a/b/c）共用 ``cs08`` 夹具：
- 每个用例把 db 模块的 DB_PATH 指到独立 tmp_path，保证真正隔离
  （db.DATA_DIR/DB_PATH 在 import 期绑定，monkeypatch 环境变量对已导入模块无效，
   因此这里直接 patch 模块属性）；
- seed 基础八表后，补入巴苗托11 低峰事件（峰值 6.2 未达门槛 8.0）
  与巴苗托12 达峰事件（峰值 9.6 >= 门槛 8.0）。
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from cs08_support import (  # noqa: E402
    BAMI,
    BAMI_OK,
    HIGH_PEAK,
    LOW_PEAK,
    THRESHOLD,
)


@pytest.fixture
def cs08(tmp_path, monkeypatch):
    import db

    data_dir = tmp_path / "cs08data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(db, "DATA_DIR", data_dir)
    monkeypatch.setattr(db, "DB_PATH", data_dir / "coldspan.sqlite3")
    db.ensure_db()

    from seed import seed_data

    seed_data()

    from services import excursion_svc

    # 巴苗托11：低峰事件——峰值还没到门槛，正是本段要拦的对象。
    low = excursion_svc.create_item(
        {"box_code": BAMI, "peak_c": LOW_PEAK, "threshold_c": THRESHOLD, "status": "未关"},
        "cs08-seed",
    )
    # 巴苗托12：达峰事件——用于争用场景下「恰好一次关闭成功」的锁验证。
    high = excursion_svc.create_item(
        {"box_code": BAMI_OK, "peak_c": HIGH_PEAK, "threshold_c": THRESHOLD, "status": "未关"},
        "cs08-seed",
    )
    return types.SimpleNamespace(
        db=db,
        BAMI=BAMI,
        BAMI_OK=BAMI_OK,
        low=low,
        high=high,
        low_peak=LOW_PEAK,
        threshold=THRESHOLD,
        high_peak=HIGH_PEAK,
    )
