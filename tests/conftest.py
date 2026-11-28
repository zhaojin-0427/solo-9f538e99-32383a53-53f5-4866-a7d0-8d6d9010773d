import os
import tempfile

import pytest

# 先给一个默认路径，保证 import 应用模块时环境变量存在；
# 每个测试函数会再切换到自己的临时数据库，用例之间完全隔离。
_tmpdir = tempfile.mkdtemp(prefix="timing-test-")
os.environ["TIMING_DB_PATH"] = os.path.join(_tmpdir, "boot.db")

from fastapi.testclient import TestClient  # noqa: E402

from app import db as db_mod  # noqa: E402
from app.main import app  # noqa: E402

GUN = 0
LAPS = 5
MIN_LAP = 10000


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("TIMING_DB_PATH", str(db_file))
    # service 模块通过 app.db.db_path() 动态取路径，无需 reload。
    assert db_mod.db_path() == str(db_file)
    with TestClient(app) as c:  # lifespan 内建表
        resp = c.put(
            "/api/config",
            json={"gun_at_ms": GUN, "required_laps": LAPS, "min_lap_ms": MIN_LAP},
        )
        assert resp.status_code == 200, resp.text
        yield c
