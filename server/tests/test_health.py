"""S0 门禁：health 契约。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from duet_langgraph.config import reset_config
from duet_langgraph.main import create_app


def make_client(tmp_path, monkeypatch, providers_payload=None):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    if providers_payload is not None:
        (tmp_path / "providers.json").write_text(
            json.dumps(providers_payload), encoding="utf-8"
        )
    return TestClient(create_app())


def test_health_shape_empty(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    res = client.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    assert set(body.keys()) == {
        "status",
        "ts",
        "env",
        "providerCount",
        "hasDefaultProvider",
    }
    assert body["status"] == "ok"
    assert isinstance(body["ts"], int)
    assert body["providerCount"] == 0
    assert body["hasDefaultProvider"] is False


def test_health_with_providers(tmp_path, monkeypatch):
    payload = {
        "providers": [
            {"id": "prov_1", "name": "DeepSeek", "protocol": "openai"},
            {"id": "prov_2", "name": "Claude", "protocol": "anthropic"},
        ],
        "defaultId": "prov_2",
    }
    client = make_client(tmp_path, monkeypatch, payload)
    body = client.get("/api/health").json()
    assert body["providerCount"] == 2
    assert body["hasDefaultProvider"] is True


def test_config_limits_endpoint_removed(tmp_path, monkeypatch):
    # v3 清场：/api/config/limits 随轮数/时长熔断一起移除
    client = make_client(tmp_path, monkeypatch)
    assert client.get("/api/config/limits").status_code == 404
