"""阶段 1 验收：服务连接分类与设置页（后端部分）。

覆盖计划第十五章阶段 1 四条验收里的三条后端项：
1. 旧格式读入一致性、三类新增连接 CRUD、各类默认互不影响、默认不可删、列表无明文密钥。
2. 四类测试接口在假服务下返回成功与失败原因。
4. 供指挥家读取的服务选项不含密钥字段。
"""

from __future__ import annotations

import base64
import gzip
import json
import threading

import pytest
from fastapi.testclient import TestClient

from duet_langgraph.ai import service_probe
from duet_langgraph.config import reset_config
from duet_langgraph.main import create_app
from duet_langgraph.store import providers as provider_store


def make_client(tmp_path, monkeypatch, payload=None):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    if payload is not None:
        (tmp_path / "providers.json").write_text(json.dumps(payload), encoding="utf-8")
    return TestClient(create_app())


LEGACY_PAYLOAD = {
    "providers": [
        {
            "id": "prov_1",
            "name": "DeepSeek",
            "baseUrl": "https://api.deepseek.com/v1",
            "apiKey": "sk-legacy-1111",
            "model": "deepseek-v4-flash",
            "protocol": "openai",
            "pricing": {
                "currency": "CNY",
                "inputPerMTok": 1,
                "outputPerMTok": 2,
                "cacheHitEnabled": True,
                "cacheHitPerMTok": 0.25,
                "cacheWriteEnabled": False,
                "cacheWritePerMTok": 0,
            },
        },
        {
            "id": "prov_2",
            "name": "Claude",
            "baseUrl": "https://api.anthropic.com",
            "apiKey": "sk-ant-legacy-2222",
            "model": "claude-x",
            "protocol": "anthropic",
        },
    ],
    "defaultId": "prov_2",
}


# ----------------------------- 验收 1：兼容与 CRUD -----------------------------


def test_legacy_file_text_and_default_unchanged(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch, LEGACY_PAYLOAD)
    body = client.get("/api/providers").json()
    assert [p["id"] for p in body["providers"]] == ["prov_1", "prov_2"]
    assert body["defaultId"] == "prov_2"
    item = body["providers"][1]
    assert set(item.keys()) == {
        "id",
        "name",
        "baseUrl",
        "model",
        "protocol",
        "pricing",
        "apiKeyMasked",
    }
    assert item["apiKeyMasked"] == "sk-***2222"

    # 四类列表：旧记录全部归为文字模型，默认连接一致
    conns = client.get("/api/service-connections").json()
    assert {c["id"] for c in conns["connections"]} == {"prov_1", "prov_2"}
    assert all(c["category"] == "text" for c in conns["connections"])
    assert conns["defaults"]["text"] == "prov_2"
    # 未配置的类别没有默认连接
    assert conns["defaults"]["tts"] == ""
    assert conns["defaults"]["asr"] == ""
    assert conns["defaults"]["image"] == ""

    # 旧格式新字段按计划补默认值
    text_item = conns["connections"][0]
    assert text_item["contextWindow"] == 256000
    assert text_item["compressionRatio"] == 0.8


def test_legacy_file_not_rewritten_on_read(tmp_path, monkeypatch):
    make_client(tmp_path, monkeypatch, LEGACY_PAYLOAD)
    raw = (tmp_path / "providers.json").read_text(encoding="utf-8")
    assert "category" not in raw
    assert "defaults" not in raw
    assert "contextWindow" not in raw


def test_three_new_categories_crud_and_independent_defaults(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch, LEGACY_PAYLOAD)

    created = client.post(
        "/api/service-connections",
        json={
            "category": "tts",
            "name": "豆包合成",
            "apiKey": "tts-key-abcdef",
            "generation": "2.0",
        },
    )
    assert created.status_code == 200
    tts = next(c for c in created.json()["connections"] if c["category"] == "tts")
    assert tts["apiKeyMasked"] == "tts***cdef"
    assert "apiKey" not in tts
    assert tts["generation"] == "2.0"
    assert tts["resourceId"] == "seed-tts-2.0"
    assert tts["baseUrl"] == "https://openspeech.bytedance.com"

    asr = client.post(
        "/api/service-connections",
        json={
            "category": "asr",
            "name": "豆包识别",
            "authMode": "appAccess",
            "appId": "app-123",
            "accessToken": "token-abcdef",
        },
    ).json()
    asr_item = next(c for c in asr["connections"] if c["category"] == "asr")
    assert asr_item["authMode"] == "appAccess"
    assert asr_item["appId"] == "app-123"
    assert "accessToken" not in asr_item
    assert asr_item["resourceId"] == "volc.seedasr.sauc.duration"
    assert asr_item["endpointVariant"] == "bigmodel_async"

    image = client.post(
        "/api/service-connections",
        json={"category": "image", "name": "方舟生图", "apiKey": "ark-key-abcdef"},
    ).json()
    image_item = next(c for c in image["connections"] if c["category"] == "image")
    assert image_item["baseUrl"] == "https://ark.cn-beijing.volces.com"
    assert image_item["model"] == "doubao-seedream-5-5-261028"

    # 每类都有自己的默认；设某一类默认不影响别的类别
    assert image["defaults"] == {
        "text": "prov_2",
        "tts": tts["id"],
        "asr": asr_item["id"],
        "image": image_item["id"],
    }
    client.put(f"/api/service-connections/default/{tts['id']}")
    after = client.get("/api/service-connections").json()["defaults"]
    assert after["text"] == "prov_2"
    assert after["tts"] == tts["id"]

    # 更新：密钥留空不修改；字段可改
    updated = client.put(
        f"/api/service-connections/{tts['id']}",
        json={
            "name": "豆包合成（改）",
            "apiKey": "",
            "generation": "2.0",
            "resourceId": "seed-tts-2.0",
        },
    ).json()
    tts2 = next(c for c in updated["connections"] if c["id"] == tts["id"])
    assert tts2["name"] == "豆包合成（改）"
    assert tts2["apiKeyMasked"] == "tts***cdef"

    # 默认连接不能删；非默认可删
    blocked = client.delete(f"/api/service-connections/{tts['id']}")
    assert blocked.status_code == 400
    assert "默认" in blocked.json()["error"]

    second_tts = client.post(
        "/api/service-connections",
        json={"category": "tts", "name": "备用合成", "apiKey": "tts-key-999999"},
    ).json()
    spare = next(c for c in second_tts["connections"] if c["name"] == "备用合成")
    assert client.delete(f"/api/service-connections/{spare['id']}").status_code == 200

    # 不存在
    assert client.put("/api/service-connections/conn_none", json={}).status_code == 404
    assert client.delete("/api/service-connections/conn_none").status_code == 400
    assert client.put("/api/service-connections/default/conn_none").status_code == 404


def test_connection_list_has_no_plaintext_secret(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    client.post(
        "/api/service-connections",
        json={"category": "image", "name": "方舟", "apiKey": "ark-plain-secret-123456"},
    )
    client.post(
        "/api/service-connections",
        json={
            "category": "asr",
            "name": "识别",
            "authMode": "appAccess",
            "appId": "app-1",
            "accessToken": "access-plain-secret-999",
        },
    )
    raw = client.get("/api/service-connections").text
    assert "ark-plain-secret-123456" not in raw
    assert "access-plain-secret-999" not in raw
    for item in client.get("/api/service-connections").json()["connections"]:
        assert not any(k in item for k in ("apiKey", "accessToken", "appSecret"))


def test_create_validation(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    assert client.post("/api/service-connections", json={"category": "nope"}).status_code == 404
    assert client.post("/api/service-connections", json={"category": "tts"}).status_code == 400
    assert (
        client.post(
            "/api/service-connections",
            json={"category": "asr", "authMode": "appAccess", "appId": "only-app"},
        ).status_code
        == 400
    )
    assert client.post("/api/service-connections", json={"category": "text"}).status_code == 400


# ----------------------------- 验收 4：指挥家服务选项 -----------------------------


def test_service_options_have_no_secret_fields(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch, LEGACY_PAYLOAD)
    client.post(
        "/api/service-connections",
        json={"category": "image", "name": "方舟", "apiKey": "ark-secret-key-123456"},
    )
    res = client.get("/api/service-options")
    assert res.status_code == 200
    body = res.json()
    assert set(body.keys()) == {"options"}
    assert set(body["options"].keys()) == {"text", "tts", "asr", "image"}

    text_option = body["options"]["text"][0]
    assert set(text_option.keys()) == {"name", "category", "available", "isDefault"}
    assert text_option["available"] is True
    assert text_option["isDefault"] is False  # prov_2 才是默认

    raw = res.text
    for secret in ("sk-legacy-1111", "sk-ant-legacy-2222", "ark-secret-key-123456"):
        assert secret not in raw
    for key in ("apiKey", "apiKeyMasked", "accessToken", "accessTokenMasked", "appId", "baseUrl"):
        assert key not in raw


# ----------------------------- 验收 2：四类测试接口（假服务） -----------------------------


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self._text = text or (json.dumps(payload) if payload is not None else "")

    async def aread(self):
        return self._text.encode()

    def json(self):
        return self._payload


class FakeStreamResponse:
    def __init__(self, status_code=200, lines=None, payload=None):
        self.status_code = status_code
        self._lines = lines or []
        self._payload = payload or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self):
        return json.dumps(self._payload).encode()


class FakeAsyncClient:
    """按 URL 分派的假 httpx.AsyncClient（覆盖 post / stream）。"""

    def __init__(self, routes, calls):
        self._routes = routes
        self._calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _pick(self, method, url):
        for matcher, handler in self._routes:
            if matcher(method, url):
                return handler
        raise AssertionError(f"未预置的请求: {method} {url}")

    async def post(self, url, **kwargs):
        handler = self._pick("POST", url)
        self._calls.append({"method": "POST", "url": url, **kwargs})
        return handler(kwargs)

    def stream(self, method, url, **kwargs):
        handler = self._pick(method, url)
        self._calls.append({"method": method, "url": url, **kwargs})
        return handler(kwargs)


def install_fake_http(monkeypatch, routes, calls):
    monkeypatch.setattr(
        service_probe.httpx,
        "AsyncClient",
        lambda **kwargs: FakeAsyncClient(routes, calls),
    )


def make_conn(client, category, *, name: str | None = None, **extra):
    payload = {"category": category, "name": name or f"{category}-conn", **extra}
    if category in ("text", "image"):
        payload.setdefault("apiKey", "sk-test-123456")
    if category == "text":
        payload.setdefault("model", "test-model")
        payload.setdefault("baseUrl", "https://text.example.com/v1")
    if category == "image":
        payload.setdefault("baseUrl", "https://ark.example.com")
    if category in ("tts", "asr"):
        payload.setdefault("apiKey", "speech-key-123456")
        payload.setdefault("baseUrl", "https://speech.example.com")
    res = client.post("/api/service-connections", json=payload)
    assert res.status_code == 200, res.text
    return next(c for c in res.json()["connections"] if c["name"] == payload["name"])


def test_adhoc_test_before_save(tmp_path, monkeypatch):
    """尚未保存的连接也能用临时凭证测试（表单里先测再存）。"""
    client = make_client(tmp_path, monkeypatch)
    calls = []
    install_fake_http(
        monkeypatch,
        [
            (
                lambda m, u: u.endswith("/images/generations"),
                lambda kw: FakeResponse(200, {"data": [{"url": "https://x/1.png"}]}),
            )
        ],
        calls,
    )
    body = client.post(
        "/api/service-connections/test",
        json={
            "category": "image",
            "name": "临时",
            "apiKey": "ark-temp-123456",
            "baseUrl": "https://ark.example.com",
        },
    ).json()
    assert body["ok"] is True, body
    assert calls[0]["headers"]["Authorization"] == "Bearer ark-temp-123456"

    # 临时凭证不落盘
    assert client.get("/api/service-connections").json()["connections"] == []
    raw = (tmp_path / "providers.json").exists() and (tmp_path / "providers.json").read_text()
    assert not raw or "ark-temp-123456" not in raw

    # 缺少必填凭证 → 400
    assert (
        client.post(
            "/api/service-connections/test", json={"category": "image", "name": "x"}
        ).status_code
        == 400
    )


def test_text_connection_test_success_and_failure(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    conn = make_conn(client, "text")
    calls = []

    def ok_handler(kwargs):
        calls.append(kwargs)
        return FakeResponse(200, {"choices": [{"message": {"content": ""}}]})

    install_fake_http(
        monkeypatch, [(lambda m, u: u.endswith("/chat/completions"), ok_handler)], calls
    )
    res = client.post(f"/api/service-connections/{conn['id']}/test", json={})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["category"] == "text"
    assert "模型 test-model" in body["detail"]
    assert calls[0]["headers"]["Authorization"] == "Bearer sk-test-123456"

    # 失败：上游 401 带可读原因
    install_fake_http(
        monkeypatch,
        [
            (
                lambda m, u: u.endswith("/chat/completions"),
                lambda kwargs: FakeResponse(401, {"error": "invalid key"}),
            )
        ],
        [],
    )
    body = client.post(f"/api/service-connections/{conn['id']}/test", json={}).json()
    assert body["ok"] is False
    assert "401" in body["detail"]
    assert "密钥无效" in body["detail"]


def test_tts_connection_test_3_and_2(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    conn3 = make_conn(client, "tts", generation="3.0")
    audio = base64.b64encode(b"fake-mp3-bytes").decode()
    lines = [
        json.dumps({"event": "ready", "session_id": "s1"}),
        json.dumps({"event": "audio", "audio": audio}),
        json.dumps(
            {"event": "final", "is_final": True, "reason": "TTS_STREAM_FINAL_REASON_CLOSED"}
        ),
    ]
    calls = []
    install_fake_http(
        monkeypatch,
        [
            (
                lambda m, u: m == "POST" and "/text-to-speech/" in u,
                lambda kw: FakeStreamResponse(200, lines),
            )
        ],
        calls,
    )
    body = client.post(
        f"/api/service-connections/{conn3['id']}/test",
        json={"voiceId": "multi_female_tuanzi_v3_uranus_bigtts"},
    ).json()
    assert body["ok"] is True, body
    assert body["audioBytes"] == len(b"fake-mp3-bytes")
    assert calls[0]["headers"]["X-Api-Key"] == "speech-key-123456"
    assert calls[0]["json"]["output_format"]["format"] == "mp3"

    # 2.0：分块 JSON，结束码 20000000
    conn2 = make_conn(client, "tts", name="tts-conn-2", generation="2.0")
    lines2 = [
        json.dumps({"code": 0, "message": "", "data": audio}),
        json.dumps({"code": 20000000, "message": "ok", "data": None}),
    ]
    calls2 = []
    install_fake_http(
        monkeypatch,
        [
            (
                lambda m, u: u.endswith("/tts/unidirectional"),
                lambda kw: FakeStreamResponse(200, lines2),
            )
        ],
        calls2,
    )
    body = client.post(
        f"/api/service-connections/{conn2['id']}/test",
        json={"voiceId": "zh_female_tuanzi_uranus_bigtts"},
    ).json()
    assert body["ok"] is True, body
    assert calls2[0]["headers"]["X-Api-Resource-Id"] == "seed-tts-2.0"
    assert calls2[0]["json"]["req_params"]["speaker"] == "zh_female_tuanzi_uranus_bigtts"

    # 失败：上游 403
    install_fake_http(
        monkeypatch,
        [
            (
                lambda m, u: u.endswith("/tts/unidirectional"),
                lambda kw: FakeStreamResponse(403, [], {"error": "denied"}),
            )
        ],
        [],
    )
    body = client.post(
        f"/api/service-connections/{conn2['id']}/test",
        json={"voiceId": "zh_female_tuanzi_uranus_bigtts"},
    ).json()
    assert body["ok"] is False
    assert "403" in body["detail"]


def test_image_connection_test_success_and_failure(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    conn = make_conn(client, "image")
    calls = []
    install_fake_http(
        monkeypatch,
        [
            (
                lambda m, u: u.endswith("/images/generations"),
                lambda kw: FakeResponse(200, {"data": [{"url": "https://x/1.png", "size": "1K"}]}),
            )
        ],
        calls,
    )
    body = client.post(f"/api/service-connections/{conn['id']}/test", json={}).json()
    assert body["ok"] is True, body
    assert body["imageCount"] == 1
    assert calls[0]["headers"]["Authorization"] == "Bearer sk-test-123456"
    assert calls[0]["json"]["watermark"] is False

    install_fake_http(
        monkeypatch,
        [
            (
                lambda m, u: u.endswith("/images/generations"),
                lambda kw: FakeResponse(
                    400, {"error": {"code": "InvalidParameter", "message": "bad size"}}
                ),
            )
        ],
        [],
    )
    body = client.post(f"/api/service-connections/{conn['id']}/test", json={}).json()
    assert body["ok"] is False
    assert "400" in body["detail"]
    assert "bad size" in body["detail"]


def test_non_ascii_or_blank_credential_reports_readable_reason(tmp_path, monkeypatch):
    """凭证进 HTTP header 前先校验，避免把 UnicodeEncodeError 直接抛给用户。"""
    client = make_client(tmp_path, monkeypatch)
    calls = []
    install_fake_http(monkeypatch, [], calls)

    # 中文占位文本：生图连接（Bearer header）
    res = client.post(
        "/api/service-connections/test",
        json={
            "category": "image",
            "name": "占位",
            "apiKey": "在此填入真实密钥",
            "baseUrl": "https://ark.example.com",
        },
    )
    body = res.json()
    assert body["ok"] is False
    assert "非 ASCII" in body["detail"]
    assert "UnicodeEncodeError" not in body["detail"]
    assert calls == []  # 未发出请求

    # 语音合成（X-Api-Key header）
    res = client.post(
        "/api/service-connections/test",
        json={
            "category": "tts",
            "name": "占位合成",
            "apiKey": "在此填入真实密钥",
            "baseUrl": "https://speech.example.com",
            "generation": "3.0",
        },
    )
    body = res.json()
    assert body["ok"] is False
    assert "非 ASCII" in body["detail"]

    # 带空白字符的密钥（复制时常见）
    res = client.post(
        "/api/service-connections/test",
        json={
            "category": "asr",
            "name": "带空格",
            "apiKey": "speech key 123",
            "baseUrl": "wss://speech.example.com",
        },
    )
    body = res.json()
    assert body["ok"] is False
    assert "空白字符" in body["detail"]
    assert calls == []


def test_voices_catalog_and_preview(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    all_voices = client.get("/api/voices").json()
    assert {g["generation"] for g in all_voices["generations"]} == {"3.0", "2.0"}
    for gen in all_voices["generations"]:
        assert gen["voices"], f"{gen['generation']} 音色为空"
        assert gen["sourceUrl"].startswith("https://")

    three = client.get("/api/voices?generation=3.0").json()
    assert three["generation"] == "3.0"
    ids = {v["id"] for v in three["voices"]}
    assert "multi_female_zhixingnv_v3_uranus_bigtts" in ids
    assert "zh_female_zhixingnv_uranus_bigtts" not in ids  # 两代不混
    assert all("previewUrl" in v for v in three["voices"])
    assert client.get("/api/voices?generation=1.0").status_code == 400

    # 试听：假服务返回音频 → 200 + base64
    conn = make_conn(client, "tts", generation="3.0")
    audio_b64 = base64.b64encode(b"preview-audio").decode()
    lines = [
        json.dumps({"event": "audio", "audio": audio_b64}),
        json.dumps(
            {"event": "final", "is_final": True, "reason": "TTS_STREAM_FINAL_REASON_CLOSED"}
        ),
    ]
    install_fake_http(
        monkeypatch,
        [(lambda m, u: "/text-to-speech/" in u, lambda kw: FakeStreamResponse(200, lines))],
        [],
    )
    res = client.post(
        f"/api/service-connections/{conn['id']}/preview",
        json={"voiceId": "multi_female_tuanzi_v3_uranus_bigtts", "text": "试听"},
    )
    assert res.status_code == 200
    body = res.json()
    assert base64.b64decode(body["audioBase64"]) == b"preview-audio"
    assert body["bytes"] == len(b"preview-audio")

    # 非合成连接不能试听
    image = make_conn(client, "image")
    assert (
        client.post(
            f"/api/service-connections/{image['id']}/preview", json={"voiceId": "x"}
        ).status_code
        == 400
    )


# ----------------------------- ASR 帧编码与假 WebSocket 服务 -----------------------------


def test_asr_frame_encoding_matches_protocol():
    payload = b'{"hello":1}'
    frame = service_probe.encode_frame(
        service_probe.MSG_FULL_REQUEST,
        service_probe.FLAG_NONE,
        service_probe.SERIAL_JSON,
        service_probe.COMP_NONE,
        payload,
    )
    # 4 字节帧头：版本 1、头长 1、消息类型 0001、flags 0000、JSON、无压缩
    assert frame[:4] == bytes((0x11, 0x10, 0x10, 0x00))
    assert int.from_bytes(frame[4:8], "big") == len(payload)
    assert frame[8:] == payload

    last = service_probe.encode_frame(
        service_probe.MSG_AUDIO_ONLY,
        service_probe.FLAG_LAST_NO_SEQ,
        service_probe.SERIAL_RAW,
        service_probe.COMP_GZIP,
        gzip.compress(b"\x00" * 10),
    )
    assert last[1] == (service_probe.MSG_AUDIO_ONLY << 4) | service_probe.FLAG_LAST_NO_SEQ
    assert last[2] == (service_probe.SERIAL_RAW << 4) | service_probe.COMP_GZIP


def test_asr_decode_server_frames():
    body = json.dumps({"result": {"text": "你好", "utterances": []}}).encode()
    frame = bytes((0x11, 0x90, 0x10, 0x00)) + len(body).to_bytes(4, "big") + body
    decoded = service_probe.decode_frame(frame)
    assert decoded["messageType"] == service_probe.MSG_FULL_RESPONSE
    assert decoded["payload"]["result"]["text"] == "你好"

    # 错误帧：4 字节错误码 + 4 字节消息长度 + UTF-8 消息
    msg = "音频格式错误".encode()
    err_payload = (45000151).to_bytes(4, "big") + len(msg).to_bytes(4, "big") + msg
    err_frame = bytes((0x11, 0xF0, 0x00, 0x00)) + len(err_payload).to_bytes(4, "big") + err_payload
    decoded = service_probe.decode_frame(err_frame)
    assert decoded["errorCode"] == 45000151
    assert decoded["errorMessage"] == "音频格式错误"


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve_fake_asr(port: int, reply: bytes, captured: dict, ready: threading.Event):
    """本地假识别服务：收三帧（配置/音频/末包），回一个响应帧。"""
    import asyncio

    import websockets

    async def handler(ws):
        frames = []
        for _ in range(3):
            frames.append(await ws.recv())
        captured["frames"] = frames
        captured["path"] = ws.request.path
        captured["headers"] = dict(ws.request.headers)
        await ws.send(reply)
        await asyncio.sleep(0.05)

    async def main():
        async with websockets.serve(handler, "127.0.0.1", port):
            ready.set()
            await asyncio.sleep(3)

    asyncio.run(main())


def test_asr_connection_test_against_fake_ws(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    conn = make_conn(client, "asr", baseUrl="", resourceId="volc.seedasr.sauc.duration")
    # baseUrl 留空时后端取默认 openspeech 地址；测试里指向本地假服务
    port = _free_port()
    result_payload = json.dumps({"result": {"text": "你好世界"}}).encode()
    reply = (
        bytes((0x11, 0x90, 0x10, 0x00)) + len(result_payload).to_bytes(4, "big") + result_payload
    )
    captured: dict = {}
    ready = threading.Event()
    thread = threading.Thread(
        target=_serve_fake_asr, args=(port, reply, captured, ready), daemon=True
    )
    thread.start()
    assert ready.wait(2)

    # 直接改存储里的地址（模拟用户填接入地址覆盖）
    provider_store.update_connection(conn["id"], {"baseUrl": f"ws://127.0.0.1:{port}"})

    body = client.post(f"/api/service-connections/{conn['id']}/test", json={}).json()
    assert body["ok"] is True, body
    assert body["text"] == "你好世界"
    assert body["endpointVariant"] == "bigmodel_async"
    assert captured["path"] == "/api/v3/sauc/bigmodel_async"
    assert captured["headers"]["x-api-resource-id"] == "volc.seedasr.sauc.duration"
    assert captured["headers"]["x-api-request-id"]
    assert len(captured["frames"]) == 3
    # 首帧是 gzip 压缩的 JSON 配置（消息类型 0001、JSON 序列化 + gzip 压缩）
    config_frame = captured["frames"][0]
    assert config_frame[:4] == bytes((0x11, 0x10, 0x11, 0x00))
    config = json.loads(gzip.decompress(config_frame[8:]))
    assert config["audio"] == {
        "format": "pcm",
        "codec": "raw",
        "rate": 16000,
        "bits": 16,
        "channel": 1,
    }
    assert config["request"]["model_name"] == "bigmodel"
    # 末包 flags = 0010
    assert (
        captured["frames"][2][1]
        == (service_probe.MSG_AUDIO_ONLY << 4) | service_probe.FLAG_LAST_NO_SEQ
    )


def test_asr_connection_test_error_frame(tmp_path, monkeypatch):
    client = make_client(tmp_path, monkeypatch)
    conn = make_conn(client, "asr", baseUrl="")
    port = _free_port()
    msg = "参数无效".encode()
    err_payload = (45000001).to_bytes(4, "big") + len(msg).to_bytes(4, "big") + msg
    reply = bytes((0x11, 0xF0, 0x00, 0x00)) + len(err_payload).to_bytes(4, "big") + err_payload
    captured: dict = {}
    ready = threading.Event()
    thread = threading.Thread(
        target=_serve_fake_asr, args=(port, reply, captured, ready), daemon=True
    )
    thread.start()
    assert ready.wait(2)
    provider_store.update_connection(conn["id"], {"baseUrl": f"ws://127.0.0.1:{port}"})

    body = client.post(f"/api/service-connections/{conn['id']}/test", json={}).json()
    assert body["ok"] is False
    assert "45000001" in body["detail"]
    assert "参数无效" in body["detail"]


def test_asr_empty_audio_is_considered_reachable(tmp_path, monkeypatch):
    """45000002（空音频）说明鉴权与配置通过，仅测试音频没有内容。"""
    client = make_client(tmp_path, monkeypatch)
    conn = make_conn(client, "asr", baseUrl="")
    port = _free_port()
    msg = b"empty audio"
    err_payload = (45000002).to_bytes(4, "big") + len(msg).to_bytes(4, "big") + msg
    reply = bytes((0x11, 0xF0, 0x00, 0x00)) + len(err_payload).to_bytes(4, "big") + err_payload
    captured: dict = {}
    ready = threading.Event()
    thread = threading.Thread(
        target=_serve_fake_asr, args=(port, reply, captured, ready), daemon=True
    )
    thread.start()
    assert ready.wait(2)
    provider_store.update_connection(conn["id"], {"baseUrl": f"ws://127.0.0.1:{port}"})

    body = client.post(f"/api/service-connections/{conn['id']}/test", json={}).json()
    assert body["ok"] is True
    assert "未识别出文本" in body["detail"]


@pytest.mark.parametrize("auth_mode", ["apiKey", "appAccess"])
def test_asr_auth_headers(tmp_path, monkeypatch, auth_mode):
    client = make_client(tmp_path, monkeypatch)
    extra = {"authMode": auth_mode}
    if auth_mode == "appAccess":
        extra.update({"appId": "app-777", "accessToken": "token-888888"})
    conn = make_conn(client, "asr", baseUrl="", **extra)
    port = _free_port()
    payload = json.dumps({"result": {"text": "ok"}}).encode()
    reply = bytes((0x11, 0x90, 0x10, 0x00)) + len(payload).to_bytes(4, "big") + payload
    captured: dict = {}
    ready = threading.Event()
    thread = threading.Thread(
        target=_serve_fake_asr, args=(port, reply, captured, ready), daemon=True
    )
    thread.start()
    assert ready.wait(2)
    provider_store.update_connection(conn["id"], {"baseUrl": f"ws://127.0.0.1:{port}"})

    body = client.post(f"/api/service-connections/{conn['id']}/test", json={}).json()
    assert body["ok"] is True, body
    headers = {k.lower(): v for k, v in captured["headers"].items()}
    if auth_mode == "appAccess":
        assert headers["x-api-app-id"] == "app-777"
        assert headers["x-api-access-key"] == "token-888888"
        assert "x-api-key" not in headers
    else:
        assert headers["x-api-key"] == "speech-key-123456"
        assert "x-api-app-id" not in headers
