"""四类服务连接路由（阶段 1）。

- ``/api/providers`` 保持 v2 契约不变（只含文字模型）。
- 本路由族提供四类的增删改查、按类默认、测试与音色试听。
- 列表响应一律不含明文密钥；内部记录只在服务端使用。
"""

from __future__ import annotations

import base64
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..ai import service_probe, voices
from ..store import providers

router = APIRouter()

CATEGORY_LABELS = {
    "text": "文字模型",
    "tts": "语音合成",
    "asr": "语音识别",
    "image": "生图",
}


def _bad(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _require_category(category: str) -> JSONResponse | None:
    if category not in providers.CATEGORIES:
        return _bad(f"未知类别：{category}（可选 {'/'.join(providers.CATEGORIES)}）", 404)
    return None


async def _json_body(request: Request) -> dict[str, Any] | None:
    try:
        body = await request.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def _credential_error(category: str, data: dict[str, Any]) -> str | None:
    """新建/更新时的必填校验（更新时空密钥代表沿用旧值，另行放行）。"""
    if category == "text":
        for key, label in (("name", "名称"), ("model", "模型标识")):
            if not str(data.get(key) or "").strip():
                return f"{label}不能为空"
        if not str(data.get("apiKey") or "").strip():
            return "密钥不能为空"
        return None
    if category == "image":
        if not str(data.get("apiKey") or "").strip():
            return "密钥不能为空"
        return None
    auth_mode = str(data.get("authMode") or "apiKey")
    if auth_mode == "appAccess":
        if not str(data.get("appId") or "").strip():
            return "应用标识不能为空"
        if not str(data.get("accessToken") or "").strip():
            return "访问令牌不能为空"
        return None
    if not str(data.get("apiKey") or "").strip():
        return "密钥不能为空"
    return None


@router.get("/api/service-connections")
async def list_connections(category: str | None = None) -> Any:
    if category is not None:
        if (err := _require_category(category)) is not None:
            return err
    return providers.list_connections(category)


@router.post("/api/service-connections")
async def create_connection(request: Request):
    body = await _json_body(request)
    if body is None:
        return _bad("参数非法")
    category = str(body.get("category") or "")
    if (err := _require_category(category)) is not None:
        return err
    if (msg := _credential_error(category, body)) is not None:
        return _bad(msg)
    providers.add_connection(category, body)
    return providers.list_connections()


@router.put("/api/service-connections/{id_}")
async def update_connection(id_: str, request: Request):
    body = await _json_body(request)
    if body is None:
        body = {}
    existing = providers.get_connection(id_)
    if existing is None:
        return _bad("服务连接不存在", 404)
    category = existing.get("category", "text")
    # 更新时：密钥/令牌留空视为不修改，仅校验非凭证的必填项
    merged = {**existing, **body}
    if category == "text" and not str(merged.get("name") or "").strip():
        return _bad("名称不能为空")
    if category in ("tts", "asr") and merged.get("authMode") == "appAccess":
        if not str(merged.get("appId") or "").strip():
            return _bad("应用标识不能为空")
    result = providers.update_connection(id_, body)
    if result is None:
        return _bad("服务连接不存在", 404)
    return providers.list_connections()


@router.delete("/api/service-connections/{id_}")
async def delete_connection(id_: str):
    ok, reason = providers.delete_connection(id_)
    if not ok:
        return _bad(reason or "删除失败")
    return providers.list_connections()


@router.put("/api/service-connections/default/{id_}")
async def set_default_connection(id_: str):
    if not providers.set_default_connection(id_):
        return _bad("服务连接不存在", 404)
    return providers.list_connections()


@router.post("/api/service-connections/test")
async def test_adhoc_connection(request: Request):
    """尚未保存时用表单里的临时凭证测试（不落盘、不回显密钥）。"""
    body = await _json_body(request)
    if body is None:
        return _bad("参数非法")
    category = str(body.get("category") or "")
    if (err := _require_category(category)) is not None:
        return err
    if (msg := _credential_error(category, body)) is not None:
        return _bad(msg)
    record = providers.normalize_for_test(category, body)
    voice_id = str(body.get("voiceId") or "")
    if category == "tts" and not voice_id:
        voice_id = voices.default_voice_id(record.get("generation", "3.0"))
    return await service_probe.run_test(record, voice_id)


@router.post("/api/service-connections/{id_}/test")
async def test_connection(id_: str, request: Request):
    record = providers.get_connection(id_)
    if record is None:
        return _bad("服务连接不存在", 404)
    body = await _json_body(request) or {}
    category = record.get("category", "text")
    voice_id = str(body.get("voiceId") or "")
    if category == "tts" and not voice_id:
        voice_id = voices.default_voice_id(record.get("generation", "3.0"))
    result = await service_probe.run_test(record, voice_id)
    return result


@router.get("/api/voices")
async def list_voices(generation: str | None = None) -> Any:
    if generation and generation not in providers.TTS_GENERATIONS:
        return _bad(f"未知代际：{generation}（可选 3.0/2.0）")
    return voices.list_voices(generation)


@router.post("/api/service-connections/{id_}/preview")
async def preview_voice(id_: str, request: Request):
    """音色试听：用该合成连接合成一句短文本，整段返回音频。"""
    record = providers.get_connection(id_)
    if record is None:
        return _bad("服务连接不存在", 404)
    if record.get("category") != "tts":
        return _bad("该连接不是语音合成连接")
    body = await _json_body(request) or {}
    voice_id = str(body.get("voiceId") or "").strip()
    if not voice_id:
        return _bad("缺少音色标识")
    text = str(body.get("text") or "").strip() or service_probe.DEFAULT_PREVIEW_TEXT
    try:
        audio, mime = await service_probe.synthesize_tts(record, text[:200], voice_id)
    except service_probe.ServiceProbeError as e:
        return _bad(str(e), 502)
    except Exception as e:  # noqa: BLE001 - 统一转成可读错误
        return _bad(f"试听失败：{type(e).__name__}: {e}", 502)
    return JSONResponse(
        {
            "voiceId": voice_id,
            "mimeType": mime,
            "audioBase64": base64.b64encode(audio).decode("ascii"),
            "bytes": len(audio),
        }
    )


@router.get("/api/service-options")
async def service_options() -> dict[str, Any]:
    """供指挥家读取的服务选项（脱敏：无任何凭证字段）。"""
    return providers.list_service_options()
