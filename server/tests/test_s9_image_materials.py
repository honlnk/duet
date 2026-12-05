"""阶段 2：生图客户端与素材存储测试。

- 生图：b64 落盘、请求体断言（水印关 / b64_json / 透明背景）、错误可读、传输重试。
- 素材：播种幂等不覆盖、save_generated 记录提示词与模型、列表与文件读取。
- 压缩：长边 768 与精确尺寸、透明像素检测。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json

import httpx
import pytest
from PIL import Image

from duet_langgraph.ai import image as image_client
from duet_langgraph.store import image_ops, materials

RECORD = {
    "category": "image",
    "baseUrl": "https://fake.ark",
    "apiKey": "ark-key",
    "model": "doubao-seedream-5-5-261028",
}


def _png(width: int = 100, height: int = 150, rgba: bool = True) -> bytes:
    img = Image.new("RGBA" if rgba else "RGB", (width, height), (200, 120, 60, 0 if rgba else 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _transport(handler) -> httpx.AsyncBaseTransport:
    return httpx.MockTransport(handler)


# ----------------------------- 生图客户端 -----------------------------


def test_image_generates_png_from_b64():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(_png()).decode(), "size": "1024x1536"}]},
        )

    raw, meta = asyncio.run(
        image_client.generate(
            RECORD, "一只猫", size="1024x1536", transparent=True, transport=_transport(handler)
        )
    )
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    assert meta["model"] == "doubao-seedream-5-5-261028"
    assert seen["url"].endswith("/api/v3/images/generations")
    assert seen["auth"] == "Bearer ark-key"
    body = seen["body"]
    assert body["response_format"] == "b64_json"
    assert body["watermark"] is False
    assert body["output_format"] == "png"
    assert body["background"] == "transparent"
    assert body["size"] == "1024x1536"


def test_image_no_transparent_flag_when_not_requested():
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "background" not in body
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(_png()).decode()}]})

    asyncio.run(image_client.generate(RECORD, "一只猫", transport=_transport(handler)))


def test_image_http_404_model_readable():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404, json={"error": {"code": "InvalidEndpointOrModel.NotFound", "message": "not found"}}
        )

    with pytest.raises(image_client.ImageError, match="模型 ID 不存在"):
        asyncio.run(image_client.generate(RECORD, "一只猫", transport=_transport(handler)))


def test_image_transport_retry_once():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("boom")
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(_png()).decode()}]})

    raw, _ = asyncio.run(image_client.generate(RECORD, "一只猫", transport=_transport(handler)))
    assert raw[:4] == b"\x89PNG"
    assert calls["n"] == 2


def test_image_empty_prompt_rejected():
    with pytest.raises(image_client.ImageError, match="为空"):
        asyncio.run(
            image_client.generate(RECORD, " ", transport=_transport(lambda r: httpx.Response(200)))
        )


def test_image_url_fallback_not_accepted():
    """上游只回 url 不回 b64 时报可读错误（链接 24 小时失效，不依赖）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"url": "https://tmp.example/a.png"}]})

    with pytest.raises(image_client.ImageError, match="b64_json"):
        asyncio.run(image_client.generate(RECORD, "一只猫", transport=_transport(handler)))


# ----------------------------- 压缩与透明检测 -----------------------------


def test_fit_long_edge_shrinks_only():
    big = _png(600, 900)
    out = image_ops.fit_long_edge(big, 768)
    img = Image.open(io.BytesIO(out))
    assert img.size == (512, 768)
    # 不放大
    same = image_ops.fit_long_edge(_png(100, 150), 768)
    assert Image.open(io.BytesIO(same)).size == (100, 150)


def test_fit_exact_resizes():
    out = image_ops.fit_exact(_png(1024, 512), 1920, 1080)
    assert Image.open(io.BytesIO(out)).size == (1920, 1080)


def test_transparent_detection():
    assert image_ops.has_transparent_pixels(_png()) is True
    opaque = Image.new("RGB", (10, 10), (255, 0, 0))
    buf = io.BytesIO()
    opaque.save(buf, format="PNG")
    assert image_ops.has_transparent_pixels(buf.getvalue()) is False


def test_bad_image_readable():
    with pytest.raises(image_ops.ImageProcessError, match="解码失败"):
        image_ops.fit_long_edge(b"not an image", 768)


# ----------------------------- 素材存储 -----------------------------


@pytest.fixture()
def materials_env(tmp_path, monkeypatch):
    """隔离 DATA_DIR + 假内置素材目录。"""
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    from duet_langgraph.config import reset_config

    reset_config()
    builtin = tmp_path / "builtin"
    builtin.mkdir()
    for i in range(2):
        (builtin / f"portrait-{i}.png").write_bytes(_png(10 + i, 15 + i))
    manifest = [
        {
            "id": f"portrait-{i}",
            "name": f"立绘{i}",
            "kind": "portrait",
            "file": f"portrait-{i}.png",
            "origin": "builtin",
        }
        for i in range(2)
    ]
    (builtin / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(materials, "builtin_dir", lambda: builtin)
    yield tmp_path
    reset_config()


def test_seed_copies_files_and_manifest(materials_env):
    seeded = materials.seed_builtins()
    assert seeded == 2
    items = materials.list_materials()
    assert {i["id"] for i in items} == {"portrait-0", "portrait-1"}
    assert all(i["exists"] for i in items)
    found = materials.get_material("portrait-0")
    assert found is not None
    entry, path = found
    assert path.is_file()


def test_seed_is_idempotent_and_never_overwrites(materials_env):
    materials.seed_builtins()
    # 用户改了文件内容
    target = materials_env / "data" / "materials" / "portrait-0.png"
    target.write_bytes(b"USER-EDITED")
    seeded_again = materials.seed_builtins()
    assert seeded_again == 0
    assert target.read_bytes() == b"USER-EDITED"


def test_save_generated_records_prompt_and_model(materials_env):
    entry = materials.save_generated(
        kind="portrait",
        name="现场生成的立绘",
        data=_png(),
        prompt="一只猫的立绘",
        model="doubao-seedream-5-5-261028",
    )
    assert entry["origin"] == "generated"
    found = materials.get_material(entry["id"])
    assert found is not None
    record, path = found
    assert record["prompt"] == "一只猫的立绘"
    assert record["model"] == "doubao-seedream-5-5-261028"
    assert path.read_bytes() == _png()


def test_save_generated_rejects_bad_kind(materials_env):
    with pytest.raises(materials.MaterialError, match="未知素材类型"):
        materials.save_generated(kind="movie", name="x", data=_png())


def test_get_material_missing(materials_env):
    assert materials.get_material("nope") is None
