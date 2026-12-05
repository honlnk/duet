"""豆包语音合成客户端（3.0 与 2.0，阶段 2）。

- 3.0：单向流式 HTTP，JSONL 事件流（ready / audio / final / error）。
- 2.0：行分隔 JSON（code / message / data / sentence / usage），code 20000000 结束。
- 输出统一 24kHz、16 位、单声道 PCM（计划 9.2）。
- 语速倍率由调用方换算（阶段语速 ÷ 240，限 0.5～2.0）。

约定：任何失败抛 ``TtsError``（中文可读原因，带上游原文摘录）；不打印、不记录密钥。
连接类传输错误自动重试一次，协议层错误不重试（由调用方决定兜底）。
"""

from __future__ import annotations

import base64
import json
import uuid
from typing import Any
from urllib.parse import quote

import httpx

SAMPLE_RATE = 24_000
BYTES_PER_SAMPLE = 2

DEFAULT_TTS_MODEL_3 = "doubao-seed-tts-3.0"
TTS_RESOURCE_ID_2 = "seed-tts-2.0"

MIN_SPEED_RATIO = 0.5
MAX_SPEED_RATIO = 2.0


class TtsError(Exception):
    """带可读原因的合成失败。"""


def _excerpt(text: str, limit: int = 200) -> str:
    return " ".join(text.split())[:limit]


def _ensure_credential(value: Any, label: str) -> None:
    text = str(value or "")
    if text and not text.isascii():
        raise TtsError(f"{label}含非 ASCII 字符（可能是残留的中文占位文本），请填写真实凭证")
    if any(ch.isspace() for ch in text):
        raise TtsError(f"{label}含空白字符，请检查复制时是否带入了空格或换行")


def _http_error(status: int, body: str) -> TtsError:
    hint = "（密钥无效或权限不足）" if status in (401, 403) else ""
    return TtsError(f"上游返回 {status}{hint}：{_excerpt(body) or '无响应体'}")


def _join(base_url: str, path: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    bare = path.split("?")[0]
    if base.endswith(bare):
        return base
    return base + path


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


# ----------------------------- 语速与分句 -----------------------------


def clamp_speed_ratio(ratio: float) -> float:
    return max(MIN_SPEED_RATIO, min(MAX_SPEED_RATIO, ratio))


def speed_ratio_for(wpm: float) -> float:
    """阶段语速（字/分）→ 合成倍率（9.2：阶段语速 ÷ 240）。"""
    return clamp_speed_ratio(wpm / 240.0)


def speech_rate_for_2_0(ratio: float) -> int:
    """倍率 → 2.0 的 speech_rate（-50～100，100 为 2 倍速）。"""
    clamped = clamp_speed_ratio(ratio)
    return max(-50, min(100, round((clamped - 1) * 100)))


_SENTENCE_ENDINGS = "。！？；!?;…"


def split_sentences(text: str, max_len: int = 200) -> list[str]:
    """按句末标点切分（保留标点）；超长无标点的整段按 max_len 硬切。"""
    parts: list[str] = []
    buf: list[str] = []
    for ch in text:
        buf.append(ch)
        if ch in _SENTENCE_ENDINGS:
            parts.append("".join(buf))
            buf = []
    if buf:
        rest = "".join(buf)
        # 剩余无句末标点：与上一句合并过短时并入，超长时硬切
        while len(rest) > max_len:
            parts.append(rest[:max_len])
            rest = rest[max_len:]
        if rest:
            if parts and len(parts[-1]) + len(rest) <= max_len:
                parts[-1] += rest
            else:
                parts.append(rest)
    return [p for p in (s.strip() for s in parts) if p]


def pcm_duration_seconds(data: bytes, sample_rate: int = SAMPLE_RATE) -> float:
    """16 位单声道 PCM 的时长（秒）。"""
    return len(data) / (BYTES_PER_SAMPLE * sample_rate)


# ----------------------------- 合成 -----------------------------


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


async def synthesize(
    record: dict[str, Any],
    text: str,
    voice_id: str,
    *,
    speed_ratio: float = 1.0,
    timeout_s: float = 30.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bytes:
    """合成一句，返回 24kHz/16bit/单声道 PCM。transport 仅供测试注入假流。"""
    if not text.strip():
        raise TtsError("合成文本为空")
    generation = record.get("generation", "3.0")
    fn = _synthesize_2_0 if generation == "2.0" else _synthesize_3_0
    call = lambda: fn(record, text, voice_id, speed_ratio, timeout_s, transport)  # noqa: E731
    return await _with_transport_retry(call)


async def _with_transport_retry(call) -> bytes:
    """连接类错误重试一次（指数退避不加，合成句级粒度足够）。"""
    try:
        return await call()
    except (TimeoutError, httpx.TransportError) as first:
        try:
            return await call()
        except (TimeoutError, httpx.TransportError):
            raise TtsError(f"合成请求传输失败（已重试一次）：{type(first).__name__}") from first


async def _synthesize_3_0(
    record: dict[str, Any],
    text: str,
    voice_id: str,
    speed_ratio: float,
    timeout_s: float,
    transport: httpx.AsyncBaseTransport | None,
) -> bytes:
    base = record.get("baseUrl") or "https://voice.cn-beijing.volces.com"
    url = _join(base, f"/api/v3/text-to-speech/{quote(voice_id, safe='')}/streaming")
    headers = {
        **_auth_headers(record),
        "X-Request-Id": str(uuid.uuid4()),
    }
    body = {
        "text": text,
        "model_id": record.get("model") or DEFAULT_TTS_MODEL_3,
        "output_format": {"format": "pcm", "sample_rate": SAMPLE_RATE},
        "voice_settings": {"speed": clamp_speed_ratio(speed_ratio)},
        "watermark": {"aigc_watermark": False},
        "text_normalization": True,
    }
    audio = bytearray()
    async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
        async with client.stream("POST", url, headers=headers, json=body) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                raise _http_error(resp.status_code, raw)
            final_seen = False
            async for line in resp.aiter_lines():
                for event in _parse_json_lines(line):
                    name = event.get("event")
                    if name == "audio":
                        chunk = event.get("audio")
                        if isinstance(chunk, str) and chunk:
                            audio.extend(base64.b64decode(chunk))
                    elif name == "error":
                        err = event.get("error") or {}
                        raise TtsError(
                            f"合成失败：{err.get('code', '')} {err.get('message', '')}".strip()
                        )
                    elif name == "final":
                        final_seen = True
            if not final_seen and not audio:
                raise TtsError("合成结束但未收到音频数据")
    if not audio:
        raise TtsError("合成结束但未收到音频数据")
    return bytes(audio)


async def _synthesize_2_0(
    record: dict[str, Any],
    text: str,
    voice_id: str,
    speed_ratio: float,
    timeout_s: float,
    transport: httpx.AsyncBaseTransport | None,
) -> bytes:
    base = record.get("baseUrl") or "https://openspeech.bytedance.com"
    url = _join(base, "/api/v3/tts/unidirectional")
    headers = {
        **_auth_headers(record),
        "X-Api-Resource-Id": record.get("resourceId") or TTS_RESOURCE_ID_2,
        "X-Api-Request-Id": str(uuid.uuid4()),
    }
    body = {
        "user": {"uid": "duet"},
        "req_params": {
            "text": text,
            "speaker": voice_id,
            "audio_params": {
                "format": "pcm",
                "sample_rate": SAMPLE_RATE,
                "speech_rate": speech_rate_for_2_0(speed_ratio),
            },
        },
    }
    audio = bytearray()
    async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
        async with client.stream("POST", url, headers=headers, json=body) as resp:
            if resp.status_code >= 400:
                raw = (await resp.aread()).decode("utf-8", errors="replace")
                raise _http_error(resp.status_code, raw)
            async for line in resp.aiter_lines():
                for event in _parse_json_lines(line):
                    code = event.get("code")
                    if code == 20000000:
                        if not audio:
                            raise TtsError("合成结束但未收到音频数据")
                        return bytes(audio)
                    if code not in (0, None):
                        message = event.get("message") or ""
                        raise TtsError(f"合成失败：{code} {message}".strip())
                    chunk = event.get("data")
                    if isinstance(chunk, str) and chunk:
                        audio.extend(base64.b64decode(chunk))
    if not audio:
        raise TtsError("合成结束但未收到音频数据")
    return bytes(audio)
