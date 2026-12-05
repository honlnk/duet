"""火山方舟生图客户端（阶段 2）。

- 接口：POST /api/v3/images/generations，Bearer 鉴权。
- 直接取 b64_json 落盘（24 小时失效的临时链接不依赖，计划 9.4）。
- 水印默认关闭（Q-10）；立绘可请求透明背景（Seedream 5.5 支持）。

约定：失败抛 ``ImageError``（中文可读原因）；不打印、不记录密钥。
连接类传输错误自动重试一次；生图耗时长，超时由调用方给足。
"""

from __future__ import annotations

import base64
from typing import Any

import httpx

DEFAULT_IMAGE_BASE = "https://ark.cn-beijing.volces.com"
DEFAULT_IMAGE_MODEL = "doubao-seedream-5-5-261028"
DEFAULT_TIMEOUT_S = 120.0


class ImageError(Exception):
    """带可读原因的生图失败。"""


def _excerpt(text: str, limit: int = 200) -> str:
    return " ".join(text.split())[:limit]


def _ensure_credential(value: Any, label: str) -> None:
    text = str(value or "")
    if text and not text.isascii():
        raise ImageError(f"{label}含非 ASCII 字符（可能是残留的中文占位文本），请填写真实凭证")
    if any(ch.isspace() for ch in text):
        raise ImageError(f"{label}含空白字符，请检查复制时是否带入了空格或换行")


def _http_error(status: int, body: str) -> ImageError:
    hint = "（密钥无效或权限不足）" if status in (401, 403) else ""
    if "InvalidEndpointOrModel" in body:
        hint = "（模型 ID 不存在：请用控制台里的完整 ID，如 doubao-seedream-5-5-261028）"
    elif "ModelNotOpen" in body:
        hint = "（该模型未开通：请到方舟控制台「开通管理」开通对应模型）"
    return ImageError(f"上游返回 {status}{hint}：{_excerpt(body) or '无响应体'}")


async def generate(
    record: dict[str, Any],
    prompt: str,
    *,
    size: str = "1024x1536",
    transparent: bool = False,
    watermark: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """生成一张图，返回 (图片字节, 元数据)。元数据含 model / size。"""
    if not prompt.strip():
        raise ImageError("生图提示词为空")
    _ensure_credential(record.get("apiKey", ""), "密钥")
    base = (record.get("baseUrl") or DEFAULT_IMAGE_BASE).strip().rstrip("/")
    path = "/api/v3/images/generations"
    url = base if base.endswith(path) else base + path
    model = record.get("model") or DEFAULT_IMAGE_MODEL
    headers = {"Authorization": f"Bearer {record.get('apiKey', '')}"}
    body: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "size": size,
        "response_format": "b64_json",
        "watermark": watermark,
        "output_format": "png",
    }
    if transparent:
        body["background"] = "transparent"

    async def _call() -> tuple[bytes, dict[str, Any]]:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            resp = await client.post(url, headers=headers, json=body)
        if resp.status_code >= 400:
            raise _http_error(resp.status_code, resp.text)
        try:
            data = resp.json()
        except ValueError as e:
            raise ImageError(f"上游响应不是 JSON：{e}") from e
        images = data.get("data") or []
        if not isinstance(images, list) or not images or not isinstance(images[0], dict):
            err = data.get("error") or {}
            if err:
                raise ImageError(
                    f"生图失败：{err.get('code', '')} {err.get('message', '')}".strip()
                )
            raise ImageError("生图响应中没有图片数据")
        b64 = images[0].get("b64_json")
        if not isinstance(b64, str) or not b64:
            raise ImageError("生图响应未包含 b64_json（请确认 response_format）")
        try:
            raw = base64.b64decode(b64)
        except Exception as e:
            raise ImageError(f"图片数据解码失败：{e}") from e
        return raw, {"model": model, "size": images[0].get("size", size)}

    try:
        return await _call()
    except httpx.TransportError:
        # 生图耗时波动大，连接类错误重试一次
        return await _call()
