"""阶段 2：语音识别客户端测试。

- 帧编码单测：帧头位域、gzip 负载、末包标志与官方示例逐字节一致。
- 假 WebSocket 服务（独立线程 + 独立事件循环）：握手头、配置帧、音频帧、
  响应帧/错误帧/超时/断线；客户端统一跑在主线程的 asyncio.run 里。
"""

from __future__ import annotations

import asyncio
import gzip
import json
import threading

import pytest

from duet_langgraph.ai import asr, service_probe
from duet_langgraph.ai import asr_frames as frames

RECORD = {
    "category": "asr",
    "baseUrl": "wss://fake.asr",
    "apiKey": "key-asr",
    "resourceId": "volc.seedasr.sauc.duration",
    "endpointVariant": "bigmodel_async",
}


# ----------------------------- 帧编码（逐字节） -----------------------------


def test_config_frame_bytes_exact():
    """完整请求帧：版本 0001 + 头长 0001 | 类型 0001 + 标志 0000 | JSON 0001 + gzip 0001 | 保留 0000。"""
    payload = gzip.compress(b'{"x":1}')
    frame = frames.encode_frame(
        frames.MSG_FULL_REQUEST, frames.FLAG_NONE, frames.SERIAL_JSON, frames.COMP_GZIP, payload
    )
    assert frame[:4] == b"\x11\x10\x11\x00"
    assert int.from_bytes(frame[4:8], "big") == len(payload)
    assert gzip.decompress(frame[8:]) == b'{"x":1}'


def test_audio_frame_bytes_exact():
    """仅音频帧：类型 0010 → 帧头第 2 字节 0x20；序列化 RAW + gzip → 第 3 字节 0x01。"""
    payload = gzip.compress(b"\x00" * 32)
    frame = frames.encode_frame(
        frames.MSG_AUDIO_ONLY, frames.FLAG_NONE, frames.SERIAL_RAW, frames.COMP_GZIP, payload
    )
    assert frame[:4] == b"\x11\x20\x01\x00"


def test_last_audio_frame_bytes_exact():
    """末包标志 0010：帧头第 2 字节 = 0x22。"""
    payload = gzip.compress(b"\x00" * 32)
    frame = frames.encode_frame(
        frames.MSG_AUDIO_ONLY, frames.FLAG_LAST_NO_SEQ, frames.SERIAL_RAW, frames.COMP_GZIP, payload
    )
    assert frame[:4] == b"\x11\x22\x01\x00"


def test_decode_response_frame_roundtrip():
    payload = gzip.compress(json.dumps({"result": {"text": "你好"}}).encode())
    frame = frames.encode_frame(
        frames.MSG_FULL_RESPONSE, frames.FLAG_NONE, frames.SERIAL_JSON, frames.COMP_GZIP, payload
    )
    decoded = frames.decode_frame(frame)
    assert decoded["messageType"] == frames.MSG_FULL_RESPONSE
    assert decoded["payload"]["result"]["text"] == "你好"


def test_decode_error_frame():
    message = b"audio timeout"
    payload = (45000081).to_bytes(4, "big") + len(message).to_bytes(4, "big") + message
    frame = frames.encode_frame(
        frames.MSG_ERROR, frames.FLAG_NONE, frames.SERIAL_RAW, frames.COMP_NONE, payload
    )
    decoded = frames.decode_frame(frame)
    assert decoded["errorCode"] == 45000081
    assert decoded["errorMessage"] == "audio timeout"


def test_decode_seq_frames():
    """真测发现：flags=0001/0011 的帧布局为 [hdr][4B seq][4B size][JSON 文档]。"""
    body = json.dumps({"result": {"text": "结果"}}).encode()
    result_frame = seq_frame(0b0001, 5, body)
    decoded = frames.decode_frame(result_frame)
    assert decoded["sequence"] == 5
    assert decoded["payload"]["result"]["text"] == "结果"

    last = frames.decode_frame(seq_frame(0b0011, -1, body))
    assert last["sequence"] == -1
    assert last["flags"] == 0b0011
    assert last["payload"]["result"]["text"] == "结果"


def test_decode_truncated_frame_raises():
    with pytest.raises(frames.FrameError):
        frames.decode_frame(b"\x11\x90\x11\x00\x00")


def test_bad_version_raises():
    payload = gzip.compress(b"{}")
    frame = bytearray(
        frames.encode_frame(
            frames.MSG_FULL_RESPONSE, 0, frames.SERIAL_JSON, frames.COMP_GZIP, payload
        )
    )
    frame[0] = 0b0010_0001  # 版本 0010
    with pytest.raises(frames.FrameError, match="版本"):
        frames.decode_frame(bytes(frame))


def test_probe_reuses_frame_module():
    """探测模块与客户端共用同一份帧实现（单一事实来源）。"""
    payload = gzip.compress(b"x")
    a = frames.encode_frame(
        frames.MSG_FULL_REQUEST, 0, frames.SERIAL_JSON, frames.COMP_GZIP, payload
    )
    b = service_probe.encode_frame(
        frames.MSG_FULL_REQUEST, 0, frames.SERIAL_JSON, frames.COMP_GZIP, payload
    )
    assert a == b
    assert service_probe.ASR_ERROR_HINTS is frames.ERROR_HINTS


# ----------------------------- 假 WebSocket 服务 -----------------------------


class FakeAsrServer:
    """本地假识别服务：校验握手与帧序列，按脚本回帧。"""

    def __init__(self) -> None:
        self.received: list[bytes] = []
        self.handshake_headers: dict[str, str] = {}
        self.responses: list[dict] = []  # 收到末包后依次推给客户端
        self.result_payloads: list[dict] = []  # 收到每个音频帧时即时回的结果
        self.error_after_last: bytes | None = None
        self.drop_before_response = False
        self.hold_after_last = False

    def handler(self):  # noqa: ANN202
        import websockets

        async def _serve(ws) -> None:
            self.handshake_headers = dict(ws.request.headers)
            got_last = False
            try:
                while True:
                    raw = await ws.recv()
                    if isinstance(raw, str):
                        raw = raw.encode()
                    self.received.append(raw)
                    frame = frames.decode_frame(raw)
                    if (
                        frame["messageType"] == frames.MSG_AUDIO_ONLY
                        and frame.get("flags") == frames.FLAG_LAST_NO_SEQ
                    ):
                        got_last = True
                    elif frame["messageType"] == frames.MSG_AUDIO_ONLY and self.result_payloads:
                        payload = self.result_payloads.pop(0)
                        await ws.send(self._json_frame(payload))
                    if got_last:
                        if self.hold_after_last:
                            continue  # 保持连接但不回帧（测客户端超时）
                        if self.drop_before_response:
                            return
                        if self.error_after_last is not None:
                            await ws.send(self.error_after_last)
                            return
                        for resp in self.responses:
                            await ws.send(self._json_frame(resp))
                        # 真实协议：最后一帧 flags=0011，承载最终完整文档
                        final_doc = {"result": {"text": ""}}
                        await ws.send(self._json_frame(final_doc, last=True))
                        return
            except Exception:  # noqa: BLE001
                return

        return websockets.serve(_serve, "127.0.0.1", 0)

    _seq_counter = 0

    def _json_frame(self, payload: dict, *, last: bool = False) -> bytes:
        """按真实协议回帧：flags=0001/0011 + [4B seq][4B size][JSON 文档]。"""
        self._seq_counter += 1
        flags = 0b0011 if last else 0b0001
        raw = json.dumps(payload, ensure_ascii=False).encode()
        return seq_frame(flags, self._seq_counter, raw)

    @staticmethod
    def error_frame(code: int, message: str) -> bytes:
        msg = message.encode()
        payload = code.to_bytes(4, "big") + len(msg).to_bytes(4, "big") + msg
        return frames.encode_frame(
            frames.MSG_ERROR, frames.FLAG_NONE, frames.SERIAL_RAW, frames.COMP_NONE, payload
        )


def seq_frame(flags: int, seq: int, body: bytes) -> bytes:
    """序列帧（扩展布局）：[hdr][4B seq][4B size][body]，真实服务实测格式。"""
    hdr = bytes((0x11, 0x90 | flags, 0x10, 0x00))
    seq_bytes = seq.to_bytes(4, "big", signed=True)
    return hdr + seq_bytes + len(body).to_bytes(4, "big") + body


END_MARKER_FRAME = seq_frame(0b0011, -1, b"")


def _start_server() -> tuple[FakeAsrServer, str, threading.Thread, asyncio.AbstractEventLoop, dict]:
    """独立线程 + 独立循环跑假服务；客户端测试用主线程 asyncio.run。"""
    server = FakeAsrServer()
    loop = asyncio.new_event_loop()
    started = threading.Event()
    port_holder: dict[str, int] = {}

    async def _run() -> None:
        serve = await server.handler()
        port = list(serve.sockets)[0].getsockname()[1]
        port_holder["port"] = port
        port_holder["serve"] = serve
        started.set()
        async with serve:
            await serve.serve_forever()

    def _serve_thread() -> None:
        try:
            loop.run_until_complete(_run())
        except RuntimeError:
            pass  # loop.stop() 使 run_until_complete 以此收尾，属预期关闭路径

    thread = threading.Thread(target=_serve_thread, daemon=True)
    thread.start()
    assert started.wait(timeout=5)
    return server, f"ws://127.0.0.1:{port_holder['port']}", thread, loop, port_holder


def _stop_server(thread: threading.Thread, loop: asyncio.AbstractEventLoop, holder: dict) -> None:
    serve = holder.get("serve")

    async def _shutdown() -> None:
        if serve is not None:
            serve.close()
            await serve.wait_closed()

    loop.call_soon_threadsafe(lambda: asyncio.create_task(_shutdown()))
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=3)
    # 收尾挂起的协程任务，避免 PytestUnhandledThreadException / Unraisable 警告
    try:
        loop.run_until_complete(loop.shutdown_asyncgens())
    finally:
        loop.close()


def _record_for(url: str) -> dict:
    return {**RECORD, "baseUrl": url}


# ----------------------------- 会话行为 -----------------------------


def test_asr_full_session_success():
    server, url, thread, loop, holder = _start_server()
    server.result_payloads = [
        {"result": {"text": "对方辩友", "utterances": [{"text": "对方辩友", "definite": False}]}}
    ]
    server.responses = [
        {
            "result": {
                "text": "对方辩友你好。",
                "utterances": [{"text": "对方辩友你好。", "definite": True}],
            }
        }
    ]

    async def run() -> str:
        stream = await asr.AsrStream.connect(_record_for(url))
        stream.send(b"\x01\x02" * 3200)  # 200ms 一包
        await asyncio.sleep(0.3)  # 等第一包的增量结果
        partial_during = stream.partial_text
        text = await stream.finish(timeout_s=10)
        await stream.close()
        assert partial_during == "对方辩友"
        return text

    try:
        text = asyncio.run(run())
    finally:
        _stop_server(thread, loop, holder)
    assert text == "对方辩友你好。"

    # 握手头（websockets 以小写键暴露）
    headers = {k.lower(): v for k, v in server.handshake_headers.items()}
    assert headers.get("x-api-key") == "key-asr"
    assert headers.get("x-api-resource-id") == "volc.seedasr.sauc.duration"
    # 帧序列：配置帧 → 音频帧 → 末包
    assert len(server.received) == 3
    config_frame = frames.decode_frame(server.received[0])
    assert config_frame["messageType"] == frames.MSG_FULL_REQUEST
    config = config_frame["payload"]
    assert config["audio"] == {
        "format": "pcm",
        "codec": "raw",
        "rate": 16000,
        "bits": 16,
        "channel": 1,
    }
    assert config["request"]["model_name"] == "bigmodel"
    audio_frame = frames.decode_frame(server.received[1])
    assert gzip.decompress(server.received[1][8:]) == b"\x01\x02" * 3200
    assert audio_frame["messageType"] == frames.MSG_AUDIO_ONLY
    last_frame = frames.decode_frame(server.received[2])
    assert last_frame["flags"] == frames.FLAG_LAST_NO_SEQ


def test_asr_error_frame_raises():
    server, url, thread, loop, holder = _start_server()
    server.error_after_last = FakeAsrServer.error_frame(45000151, "bad audio")

    async def run() -> None:
        stream = await asr.AsrStream.connect(_record_for(url))
        stream.send(b"\x00" * 320)
        with pytest.raises(asr.AsrError, match="45000151"):
            await stream.finish(timeout_s=10)
        await stream.close()

    try:
        asyncio.run(run())
    finally:
        _stop_server(thread, loop, holder)


def test_asr_finish_timeout():
    server, url, thread, loop, holder = _start_server()
    server.hold_after_last = True  # 不回帧且不关连接

    async def run() -> None:
        stream = await asr.AsrStream.connect(_record_for(url))
        try:
            with pytest.raises(asr.AsrError, match="超时"):
                await stream.finish(timeout_s=0.5)
        finally:
            await stream.close()

    try:
        asyncio.run(run())
    finally:
        _stop_server(thread, loop, holder)


def test_asr_server_drop_after_last_with_text_uses_partial():
    """末包后服务端直接关闭：已有文本按最终结果兜底。"""
    server, url, thread, loop, holder = _start_server()
    server.result_payloads = [{"result": {"text": "部分结果"}}]
    server.drop_before_response = True

    async def run() -> str:
        stream = await asr.AsrStream.connect(_record_for(url))
        stream.send(b"\x00" * 320)
        await asyncio.sleep(0.3)
        text = await stream.finish(timeout_s=10)
        await stream.close()
        return text

    try:
        text = asyncio.run(run())
    finally:
        _stop_server(thread, loop, holder)
    assert text == "部分结果"


def test_asr_server_close_without_result_is_error():
    """末包后服务端关闭且没给过任何文本：按连接中断报错。"""
    server, url, thread, loop, holder = _start_server()
    server.drop_before_response = True

    async def run() -> None:
        stream = await asr.AsrStream.connect(_record_for(url))
        stream.send(b"\x00" * 320)
        try:
            with pytest.raises(asr.AsrError):
                await stream.finish(timeout_s=5)
        finally:
            await stream.close()

    try:
        asyncio.run(run())
    finally:
        _stop_server(thread, loop, holder)


def test_asr_unreachable_endpoint_readable():
    """连不上的地址：可读 AsrError 而非底层异常。"""

    async def run() -> None:
        with pytest.raises(asr.AsrError, match="识别连接失败"):
            await asr.AsrStream.connect({"baseUrl": "ws://127.0.0.1:1", "apiKey": "k"})

    asyncio.run(run())


def test_build_config_async_variant_toggle():
    cfg = asr.build_config({"endpointVariant": "bigmodel_async"})
    assert cfg["request"]["enable_nonstream"] is True
    cfg2 = asr.build_config({"endpointVariant": "bigmodel"})
    assert cfg2["request"]["enable_nonstream"] is False


def test_asr_config_frame_matches_probe_path():
    """客户端配置帧与阶段 1 探测的配置帧内容一致（同一 record）。"""
    record = {**RECORD}
    client_cfg = json.dumps(asr.build_config(record), ensure_ascii=False).encode()
    probe_cfg = json.dumps(service_probe.build_asr_config(record), ensure_ascii=False).encode()
    assert client_cfg == probe_cfg
