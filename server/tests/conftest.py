"""测试基座：每测试隔离 DATA_DIR + 干净的配置单例。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from duet_langgraph.config import reset_config
from duet_langgraph.main import create_app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    # monkeypatch 自动还原，避免 DATA_DIR 泄漏污染后续测试的默认目录解析
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    with TestClient(create_app()) as c:
        yield c
    reset_config()
