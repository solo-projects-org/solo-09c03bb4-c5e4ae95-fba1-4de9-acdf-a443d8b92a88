"""pytest 夹具：每个测试使用独立临时 SQLite 与 CSV 目录。"""

import importlib
import os
import sys
import tempfile

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("TIDES_DB_PATH", str(tmp_path / "tides.db"))
    monkeypatch.setenv("TIDES_CSV_DIR", str(tmp_path / "csv"))

    import app.main as main
    importlib.reload(main)  # 重新读取环境变量并新建 Database
    with TestClient(main.app) as c:
        c.db_path = str(tmp_path / "tides.db")
        yield c
    main.db.conn.close()
