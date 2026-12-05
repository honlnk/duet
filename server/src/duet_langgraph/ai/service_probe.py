"""四类服务连接的连通性测试与最小语音合成（阶段 1）。

本模块只做「够用」的探测，完整流式客户端在阶段 2 重写：
- 文字模型：按协议发一次最小请求（max_tokens=1）。
- 语音合成：3.0 走 JSONL 事件流，2.0 走分块 JSON；聚合成整段音频返回。
- 语音识别：按官方二进制帧协议握手、发配置帧与一小段静音、读响应/错误帧。
- 生图：调方舟 images/generations，data 非空即成功。

约定：错误信息返回中文可读原因；任何路径都不打印或记录密钥。
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import time
import uuid
from typing import Any
from urllib.parse import quote

import httpx

TIMEOUT_S = 20.0

# ASR 二进制帧常量（官方文档 asr_doc.md §3）
_PROTO_VERSION = 0b0001
_HEADER_SIZE = 0b0001
MSG_FULL_REQUEST = 0b0001
MSG_AUDIO_ONLY = 0b0010
MSG_FULL_RESPONSE = 0b1001
MSG_ERROR = 0b1111
FLAG_NONE = 0b0000
FLAG_LAST_NO_SEQ = 0b0010
SERIAL_RAW = 0b0000
SERIAL_JSON = 0b0001
COMP_NONE = 0b0000
COMP_GZIP = 0b0001

ASR_EMPTY_AUDIO = 45000002
ASR_ERROR_HINTS: dict[int, str] = {
    45000001: "参数无效",
    45000002: "空音频",
    45000081: "等包超时",
    45000151: "音频格式错误",
    55000031: "服务繁忙",
}

DEFAULT_PREVIEW_TEXT = "你好，这是语音连接的试听。"


class ServiceProbeError(Exception):
    """带可读原因的探测失败。"""


# ----------------------------- 通用 -----------------------------


def _join(base_url: str, path: str) -> str:
    """拼接地址：base 已含该路径时原样使用，便于用户填完整端点。"""
    base = (base_url or "").strip().rstrip("/")
    bare = path.split("?")[0]
    if base.endswith(bare):
        return base
    return base + path


def _excerpt(text: str, limit: int = 200) -> str:
    text = " ".join(text.split())
    return text[:limit]


async def _read_error(resp: httpx.Response) -> str:
    try:
        text = (await resp.aread()).decode("utf-8", errors="replace")
    except Exception:
        text = ""
    return _excerpt(text)


def _http_error(status: int, body: str) -> ServiceProbeError:
    hint = "（密钥无效或权限不足）" if status in (401, 403) else ""
    if "InvalidEndpointOrModel" in body:
        hint = "（模型 ID 不存在或未开通：请用控制台里的完整 ID，如 doubao-seedream-5-5-261028）"
    elif "ModelNotOpen" in body:
        hint = "（该模型未开通：请到方舟控制台「开通管理」开通对应模型）"
    body = body or "无响应体"
    return ServiceProbeError(f"上游返回 {status}{hint}：{body}")


def _ensure_credential(value: Any, label: str) -> None:
    """凭证会进 HTTP header，非 ASCII 或含空白时报可读原因而不是 UnicodeEncodeError。"""
    text = str(value or "")
    if text and not text.isascii():
        raise ServiceProbeError(
            f"{label}含非 ASCII 字符（可能是残留的中文占位文本），请填写真实凭证"
        )
    if any(ch.isspace() for ch in text):
        raise ServiceProbeError(f"{label}含空白字符，请检查复制时是否带入了空格或换行")


def _auth_headers(record: dict[str, Any]) -> dict[str, str]:
    if record.get("authMode") == "appAccess":
        _ensure_credential(record.get("appId", ""), "应用标识")
        _ensure_credential(record.get("accessToken", ""), "访问令牌")
        return {
            "X-Api-App-Id": record.get("appId", ""),
            "X-Api-Access-Key": record.get("accessToken", ""),
        }
    _ensure_credential(record.get("apiKey", ""), "密钥")
    return {"X-Api-Key": record.get("apiKey", "")}


# ----------------------------- 文字模型 -----------------------------


async def test_text(record: dict[str, Any]) -> dict[str, Any]:
    base = record.get("baseUrl", "").rstrip("/")
    model = record.get("model", "")
    api_key = record.get("apiKey", "")
    protocol = record.get("protocol", "openai")
    _ensure_credential(api_key, "密钥")

    async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
        if protocol == "anthropic":
            resp = await client.post(
                f"{base}/v1/messages",
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
                json={
                    "model": model,
                    "max_tokens": 1,
                    "messages": [{"role": "user", "content": "ping"}],
                },
            )
        elif protocol == "gemini":
            url = f"{base}/v1beta/models/{quote(model)}:generateContent"
            resp = await client.post(
                url,
                params={"key": api_key},
                json={
                    "contents": [{"parts": [{"text": "ping"}]}],
                    "generationConfig": {"maxOutputTokens": 1},
                },
            )
        elif protocol == "openai-responses":
            resp = await client.post(
                f"{base}/responses",
                headers={"Authorization": f"Bearer {api_key}"},
                json={"model": model, "input": "ping", "max_output_tokens": 16},
            )
        else:
            resp = await client.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 1,
                },
            )

    if resp.status_code >= 400:
        raise _http_error(resp.status_code, await _read_error(resp))
    try:
        data = resp.json()
    except ValueError as e:
        raise ServiceProbeError(f"上游响应不是 JSON：{e}") from e
    return {"detail": f"模型 {model or '(未填)'} 响应正常", "model": model, "response": data}


# ----------------------------- 语音合成 -----------------------------


def _parse_json_lines(raw: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


async def synthesize_tts(
    record: dict[str, Any], text: str, voice_id: str
) -> tuple[bytes, str]:
    """最小合成实现：返回 (音频字节, mime)。3.0 返回 mp3，2.0 返回 mp3。"""
    generation = record.get("generation", "3.0")
    if generation == "2.0":
        return await _synthesize_tts_2(record, text, voice_id)
    return await _synthesize_tts_3(record, text, voice_id)


async def _synthesize_tts_3(
    record: dict[str, Any], text: str, voice_id: str
) -> tuple[bytes, str]:
    base = record.get("baseUrl", "")
    url = _join(base, f"/api/v3/text-to-speech/{quote(voice_id, safe='')}/streaming")
    _ensure_credential(record.get("apiKey", ""), "密钥")
    headers = {"X-Api-Key": record.get("apiKey", ""), "X-Request-Id": str(uuid.uuid4())}
    body = {
        "text": text,
        "model_id": record.get("model") or "doubao-seed-tts-3.0",
        "output_format": {"format": "mp3", "sample_rate": 24000},
        "voice_settings": {"speed": 1.0},
        "watermark": {"aigc_watermark": False},
        "text_normalization": True,
    }
    audio = bytearray()
    async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
        async with client.stream("POST", url, headers=headers, json=body) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                raise _http_error(resp.status_code, _excerpt(raw))
            async for line in resp.aiter_lines():
                for event in _parse_json_lines(line):
                    name = event.get("event")
                    if name == "audio":
                        chunk = event.get("audio")
                        if isinstance(chunk, str) and chunk:
                            audio.extend(base64.b64decode(chunk))
                    elif name == "error":
                        err = event.get("error") or {}
                        raise ServiceProbeError(
                            f"合成失败：{err.get('code', '')} {err.get('message', '')}".strip()
                        )
                    elif name == "final":
                        return bytes(audio), "audio/mpeg"
    if not audio:
        raise ServiceProbeError("合成结束但未收到音频数据")
    return bytes(audio), "audio/mpeg"


async def _synthesize_tts_2(
    record: dict[str, Any], text: str, voice_id: str
) -> tuple[bytes, str]:
    base = record.get("baseUrl", "")
    url = _join(base, "/api/v3/tts/unidirectional")
    headers = {
        **_auth_headers(record),
        "X-Api-Resource-Id": record.get("resourceId") or "seed-tts-2.0",
        "X-Api-Request-Id": str(uuid.uuid4()),
    }
    body = {
        "user": {"uid": "duet"},
        "req_params": {
            "text": text,
            "speaker": voice_id,
            "audio_params": {"format": "mp3", "sample_rate": 24000},
        },
    }
    audio = bytearray()
    async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
        async with client.stream("POST", url, headers=headers, json=body) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                raise _http_error(resp.status_code, _excerpt(raw))
            async for line in resp.aiter_lines():
                for event in _parse_json_lines(line):
                    code = event.get("code")
                    if code == 20000000:
                        return bytes(audio), "audio/mpeg"
                    if code not in (0, None):
                        message = event.get("message") or ""
                        raise ServiceProbeError(f"合成失败：{code} {message}".strip())
                    chunk = event.get("data")
                    if isinstance(chunk, str) and chunk:
                        audio.extend(base64.b64decode(chunk))
    if not audio:
        raise ServiceProbeError("合成结束但未收到音频数据")
    return bytes(audio), "audio/mpeg"


async def test_tts(record: dict[str, Any], voice_id: str) -> dict[str, Any]:
    audio, mime = await synthesize_tts(record, "你好，这是语音合成连接测试。", voice_id)
    if not audio:
        raise ServiceProbeError("未收到音频数据")
    return {
        "detail": f"合成成功：{voice_id}，{len(audio)} 字节音频",
        "voiceId": voice_id,
        "audioBytes": len(audio),
        "mimeType": mime,
    }


# ----------------------------- 语音识别（二进制帧） -----------------------------


def encode_frame(
    message_type: int,
    flags: int,
    serialization: int,
    compression: int,
    payload: bytes,
) -> bytes:
    """按官方协议组帧：4 字节帧头 + 4 字节大端负载长度 + 负载。"""
    header = bytes(
        (
            (_PROTO_VERSION << 4) | _HEADER_SIZE,
            (message_type << 4) | flags,
            (serialization << 4) | compression,
            0,
        )
    )
    return header + len(payload).to_bytes(4, "big") + payload


def decode_frame(data: bytes) -> dict[str, Any]:
    """解析服务端响应帧；错误帧返回 errorCode/errorMessage。"""
    if len(data) < 8:
        raise ServiceProbeError("响应帧长度不足")
    b0, b1, b2, _ = data[:4]
    message_type = b1 >> 4
    serialization = b2 >> 4
    compression = b2 & 0x0F
    size = int.from_bytes(data[4:8], "big")
    payload = data[8 : 8 + size]
    if compression == COMP_GZIP and payload:
        try:
            payload = gzip.decompress(payload)
        except OSError as e:
            raise ServiceProbeError(f"响应负载解压失败：{e}") from e

    if message_type == MSG_ERROR:
        if len(payload) < 8:
            raise ServiceProbeError("错误帧长度不足")
        code = int.from_bytes(payload[:4], "big")
        msg_size = int.from_bytes(payload[4:8], "big")
        message = payload[8 : 8 + msg_size].decode("utf-8", errors="replace")
        return {"messageType": message_type, "errorCode": code, "errorMessage": message}

    parsed: Any = payload
    if serialization == SERIAL_JSON and payload:
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            parsed = payload.decode("utf-8", errors="replace")
    return {"messageType": message_type, "payload": parsed}


def build_asr_config(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "user": {"uid": "duet"},
        "audio": {"format": "pcm", "codec": "raw", "rate": 16000, "bits": 16, "channel": 1},
        "request": {
            "model_name": "bigmodel",
            "enable_itn": True,
            "enable_punc": True,
            "enable_ddc": True,
            "show_utterances": True,
            "enable_nonstream": record.get("endpointVariant") == "bigmodel_async",
            "result_type": "full",
        },
    }


async def test_asr(record: dict[str, Any]) -> dict[str, Any]:
    import websockets

    base = record.get("baseUrl") or "wss://openspeech.bytedance.com"
    variant = record.get("endpointVariant") or "bigmodel_async"
    url = _join(base, f"/api/v3/sauc/{variant}")
    headers = {
        **_auth_headers(record),
        "X-Api-Resource-Id": record.get("resourceId") or "volc.seedasr.sauc.duration",
        "X-Api-Request-Id": str(uuid.uuid4()),
    }

    config = json.dumps(build_asr_config(record), ensure_ascii=False).encode()
    config_frame = encode_frame(
        MSG_FULL_REQUEST, FLAG_NONE, SERIAL_JSON, COMP_GZIP, gzip.compress(config)
    )
    # 200ms 16kHz/16bit/单声道静音 = 6400 字节；仅用于验证链路与配置
    silence = b"\x00" * 6400
    audio_frame = encode_frame(
        MSG_AUDIO_ONLY, FLAG_NONE, SERIAL_RAW, COMP_GZIP, gzip.compress(silence)
    )
    last_frame = encode_frame(
        MSG_AUDIO_ONLY, FLAG_LAST_NO_SEQ, SERIAL_RAW, COMP_GZIP, gzip.compress(silence)
    )

    try:
        async with websockets.connect(
            url, additional_headers=headers, open_timeout=TIMEOUT_S
        ) as ws:
            await ws.send(config_frame)
            await ws.send(audio_frame)
            await ws.send(last_frame)
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=TIMEOUT_S)
                if isinstance(raw, str):
                    raw = raw.encode()
                frame = decode_frame(raw)
                if "errorCode" in frame:
                    code = int(frame["errorCode"])
                    message = frame.get("errorMessage") or ASR_ERROR_HINTS.get(code, "")
                    if code == ASR_EMPTY_AUDIO:
                        return {
                            "detail": "连接与鉴权正常；测试音频未识别出文本",
                            "resourceId": headers["X-Api-Resource-Id"],
                            "endpointVariant": variant,
                        }
                    hint = ASR_ERROR_HINTS.get(code, "识别失败")
                    raise ServiceProbeError(f"识别服务返回 {code}（{hint}）：{message}")
                payload = frame.get("payload")
                text = ""
                if isinstance(payload, dict):
                    result = payload.get("result")
                    if isinstance(result, dict):
                        text = str(result.get("text") or "")
                if text:
                    return {
                        "detail": f"识别成功：{text}",
                        "text": text,
                        "resourceId": headers["X-Api-Resource-Id"],
                        "endpointVariant": variant,
                    }
                # 无文本的服务端响应也说明鉴权与配置通过
                return {
                    "detail": "连接与鉴权正常；测试音频未识别出文本",
                    "resourceId": headers["X-Api-Resource-Id"],
                    "endpointVariant": variant,
                }
    except ServiceProbeError:
        raise
    except Exception as e:
        name = type(e).__name__
        status = getattr(e, "status_code", None) or getattr(
            getattr(e, "response", None), "status_code", None
        )
        if status in (401, 403):
            raise ServiceProbeError(f"握手被拒绝（{status}）：密钥无效或未开通该资源") from e
        if "InvalidStatus" in name:
            raise ServiceProbeError(f"WebSocket 握手失败：{e}") from e
        if isinstance(e, TimeoutError):
            raise ServiceProbeError("连接或等待识别结果超时") from e
        raise ServiceProbeError(f"识别连接失败：{e}") from e


# ----------------------------- 生图 -----------------------------


async def test_image(record: dict[str, Any]) -> dict[str, Any]:
    base = record.get("baseUrl", "").rstrip("/")
    url = _join(base, "/api/v3/images/generations")
    _ensure_credential(record.get("apiKey", ""), "密钥")
    headers = {"Authorization": f"Bearer {record.get('apiKey', '')}"}
    body = {
        "model": record.get("model") or "doubao-seedream-5-5-261028",
        "prompt": "一只坐在窗台上的橘猫，扁平插画风格",
        "size": "1K",
        "response_format": "url",
        "watermark": False,
        "output_format": "png",
    }
    async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
        resp = await client.post(url, headers=headers, json=body)
    if resp.status_code >= 400:
        raise _http_error(resp.status_code, await _read_error(resp))
    try:
        data = resp.json()
    except ValueError as e:
        raise ServiceProbeError(f"上游响应不是 JSON：{e}") from e
    images = data.get("data") or []
    if not isinstance(images, list) or not images:
        err = data.get("error") or {}
        if err:
            raise ServiceProbeError(
                f"生图失败：{err.get('code', '')} {err.get('message', '')}".strip()
            )
        raise ServiceProbeError("生图响应中没有图片数据")
    first = images[0] if isinstance(images[0], dict) else {}
    return {
        "detail": f"生图成功：{len(images)} 张，模型 {body['model']}",
        "model": body["model"],
        "imageCount": len(images),
        "size": first.get("size", ""),
    }


# ----------------------------- 分发 -----------------------------


async def run_test(record: dict[str, Any], voice_id: str) -> dict[str, Any]:
    """按类别执行测试，统一返回 {ok, category, detail, latencyMs, ...}。"""
    category = record.get("category", "text")
    started = time.perf_counter()
    try:
        if category == "text":
            extra = await test_text(record)
        elif category == "tts":
            extra = await test_tts(record, voice_id)
        elif category == "asr":
            extra = await test_asr(record)
        elif category == "image":
            extra = await test_image(record)
        else:
            raise ServiceProbeError(f"未知类别：{category}")
    except ServiceProbeError as e:
        return {
            "ok": False,
            "category": category,
            "detail": str(e),
            "latencyMs": int((time.perf_counter() - started) * 1000),
        }
    except httpx.TimeoutException:
        return {
            "ok": False,
            "category": category,
            "detail": "请求超时，请检查网络或接口地址",
            "latencyMs": int((time.perf_counter() - started) * 1000),
        }
    except Exception as e:  # noqa: BLE001 - 兜底：任何异常都要变成可读原因
        return {
            "ok": False,
            "category": category,
            "detail": f"测试失败：{type(e).__name__}: {e}",
            "latencyMs": int((time.perf_counter() - started) * 1000),
        }
    result = {
        "ok": True,
        "category": category,
        "detail": extra.pop("detail"),
        "latencyMs": int((time.perf_counter() - started) * 1000),
    }
    result.update(extra)
    return result
