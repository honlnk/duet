"""阶段 2：语音合成客户端（3.0 / 2.0）假流测试。

按官方文档构造事件流：3.0 的 JSONL 事件、2.0 的行分隔 JSON；
断言解析、错误处理、超时与传输重试。
"""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import pytest

from duet_langgraph.ai import tts


def _sse_line(event: dict) -> str:
    return json.dumps(event, ensure_ascii=False)


def _pcm(seconds: float = 0.1) -> bytes:
    return b"\x01\x02" * int(24000 * seconds)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


RECORD_3 = {
    "category": "tts",
    "generation": "3.0",
    "baseUrl": "https://fake.tts",
    "apiKey": "key-3",
    "model": "doubao-seed-tts-3.0",
}
RECORD_2 = {
    "category": "tts",
    "generation": "2.0",
    "baseUrl": "https://fake.tts",
    "apiKey": "key-2",
    "resourceId": "seed-tts-2.0",
}


def _transport_3(handler) -> httpx.AsyncBaseTransport:
    return httpx.MockTransport(handler)


# ----------------------------- 分句与语速 -----------------------------


def test_split_sentences_keeps_punctuation():
    assert tts.split_sentences("你好。世界！真的吗？") == ["你好。", "世界！", "真的吗？"]
    assert tts.split_sentences("第一句；第二句。") == ["第一句；", "第二句。"]


def test_split_sentences_without_ending():
    assert tts.split_sentences("没有句末标点") == ["没有句末标点"]
    # 超长无标点硬切
    long = "字" * 450
    parts = tts.split_sentences(long, max_len=200)
    assert [len(p) for p in parts] == [200, 200, 50]


def test_split_sentences_merges_short_tail():
    assert tts.split_sentences("一句。尾", max_len=10) == ["一句。尾"]


def test_speed_ratio_and_2_0_mapping():
    assert tts.speed_ratio_for(240) == 1.0
    assert tts.speed_ratio_for(120) == 0.5
    assert tts.speed_ratio_for(600) == 2.0
    assert 0.5 < tts.speed_ratio_for(280) < 1.2
    # 2.0 speech_rate：-50～100
    assert tts.speech_rate_for_2_0(1.0) == 0
    assert tts.speech_rate_for_2_0(2.0) == 100
    assert tts.speech_rate_for_2_0(0.5) == -50
    assert tts.speech_rate_for_2_0(1.2) == 20


def test_pcm_duration():
    assert tts.pcm_duration_seconds(b"\x00\x00" * 24000) == pytest.approx(1.0)


# ----------------------------- 3.0 JSONL 事件流 -----------------------------


def test_tts_3_assembles_pcm_and_sends_expected_body():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("X-Api-Key")
        seen["body"] = json.loads(request.content)
        events = [
            {"event": "ready", "session_id": "s1"},
            {"event": "audio", "audio": _b64(_pcm(0.05))},
            {"event": "audio", "audio": _b64(_pcm(0.05))},
            {"event": "final", "reason": "TTS_STREAM_FINAL_REASON_CLOSED"},
        ]
        body = "\n".join(_sse_line(e) for e in events)
        return httpx.Response(200, content=body.encode())

    pcm = asyncio.run(
        tts.synthesize(
            RECORD_3, "你好。", "voice-a", speed_ratio=1.2, transport=_transport_3(handler)
        )
    )
    assert pcm == _pcm(0.05) + _pcm(0.05)
    assert seen["url"].endswith("/api/v3/text-to-speech/voice-a/streaming")
    assert seen["auth"] == "key-3"
    body = seen["body"]
    assert body["output_format"]["format"] == "pcm"
    assert body["output_format"]["sample_rate"] == 24000
    assert body["voice_settings"]["speed"] == pytest.approx(1.2)
    assert body["watermark"] == {"aigc_watermark": False}
    assert body["text_normalization"] is True


def test_tts_3_error_event_raises_readable():
    def handler(request: httpx.Request) -> httpx.Response:
        body = _sse_line({"event": "error", "error": {"code": 50000001, "message": "内部错误"}})
        return httpx.Response(200, content=body.encode())

    with pytest.raises(tts.TtsError, match="50000001 内部错误"):
        asyncio.run(tts.synthesize(RECORD_3, "你好。", "v", transport=_transport_3(handler)))


def test_tts_3_http_401_readable():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, content=b'{"message":"Invalid X-Api-Key"}')

    with pytest.raises(tts.TtsError, match="401"):
        asyncio.run(tts.synthesize(RECORD_3, "你好。", "v", transport=_transport_3(handler)))


def test_tts_3_without_audio_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=_sse_line({"event": "final", "reason": "closed"}).encode()
        )

    with pytest.raises(tts.TtsError, match="未收到音频"):
        asyncio.run(tts.synthesize(RECORD_3, "你好。", "v", transport=_transport_3(handler)))


def test_tts_3_transport_error_retries_once():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("boom")
        events = [
            {"event": "audio", "audio": _b64(_pcm(0.1))},
            {"event": "final", "reason": "closed"},
        ]
        return httpx.Response(200, content="\n".join(_sse_line(e) for e in events).encode())

    pcm = asyncio.run(tts.synthesize(RECORD_3, "你好。", "v", transport=_transport_3(handler)))
    assert pcm == _pcm(0.1)
    assert calls["n"] == 2


def test_tts_3_transport_error_twice_raises_readable():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectError("boom")

    with pytest.raises(tts.TtsError, match="传输失败"):
        asyncio.run(tts.synthesize(RECORD_3, "你好。", "v", transport=_transport_3(handler)))
    assert calls["n"] == 2


def test_tts_timeout_raises_tts_error():
    class TimeoutTransport(httpx.AsyncBaseTransport):
        def handle_async_request(self, request):
            raise httpx.ReadTimeout("timed out")

    with pytest.raises(tts.TtsError, match="传输失败"):
        asyncio.run(
            tts.synthesize(RECORD_3, "你好。", "v", timeout_s=0.2, transport=TimeoutTransport())
        )


# ----------------------------- 2.0 行分隔 JSON -----------------------------


def test_tts_2_assembles_pcm_and_maps_speech_rate():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        lines = [
            {"code": 0, "data": _b64(_pcm(0.05))},
            {"code": 0, "data": _b64(_pcm(0.05))},
            {"code": 20000000, "message": "success", "usage": 10},
        ]
        return httpx.Response(200, content="\n".join(_sse_line(e) for e in lines).encode())

    pcm = asyncio.run(
        tts.synthesize(
            RECORD_2, "你好。", "voice-b", speed_ratio=1.5, transport=_transport_3(handler)
        )
    )
    assert pcm == _pcm(0.05) + _pcm(0.05)
    assert seen["headers"].get("x-api-resource-id") == "seed-tts-2.0"
    audio = seen["body"]["req_params"]["audio_params"]
    assert audio["format"] == "pcm"
    assert audio["sample_rate"] == 24000
    assert audio["speech_rate"] == 50  # 1.5 倍速


def test_tts_2_error_code_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=_sse_line({"code": 30000001, "message": "参数错误"}).encode()
        )

    with pytest.raises(tts.TtsError, match="30000001"):
        asyncio.run(tts.synthesize(RECORD_2, "你好。", "v", transport=_transport_3(handler)))


def test_tts_2_app_access_auth():
    record = {**RECORD_2, "authMode": "appAccess", "appId": "app1", "accessToken": "tok1"}
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["headers"] = dict(request.headers)
        lines = [{"code": 0, "data": _b64(_pcm(0.05))}, {"code": 20000000}]
        return httpx.Response(200, content="\n".join(_sse_line(e) for e in lines).encode())

    asyncio.run(tts.synthesize(record, "你好。", "v", transport=_transport_3(handler)))
    assert seen["headers"].get("x-api-app-id") == "app1"
    assert seen["headers"].get("x-api-access-key") == "tok1"


def test_tts_empty_text_rejected():
    with pytest.raises(tts.TtsError, match="为空"):
        asyncio.run(
            tts.synthesize(
                RECORD_3, "  ", "v", transport=_transport_3(lambda r: httpx.Response(200))
            )
        )


def test_tts_non_ascii_credential_readable():
    record = {**RECORD_3, "apiKey": "中文占位密钥"}
    with pytest.raises(tts.TtsError, match="非 ASCII"):
        asyncio.run(
            tts.synthesize(
                record, "你好。", "v", transport=_transport_3(lambda r: httpx.Response(200))
            )
        )
