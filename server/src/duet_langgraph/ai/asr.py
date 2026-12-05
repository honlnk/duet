"""豆包流式语音识别客户端（二进制帧协议，阶段 2）。

用途（计划 9.3）：房间通道把浏览器 200ms/包的 16kHz PCM 转发到这里，
这里与字节保持双向流式连接，持续解析增量结果。

用法::

    stream = await AsrStream.connect(record)
    stream.send(pcm_bytes)          # 浏览器每 200ms 一包，按序转发（gzip 压缩）
    text = await stream.finish()    # 发末包并等待最终文本（含超时）
    # 识别过程中可随时读 stream.partial_text / stream.definite_text 取增量

约定：失败以 ``AsrError`` 表达（含错误码中文提示）；不打印、不记录密钥。
最终文本的判定：末包发出后收到的第一个带 result 的响应帧即最终结果
（与阶段 1 探测的真测行为一致）；服务端在末包前关闭连接则报错。
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import uuid
from typing import Any

import websockets

from .asr_frames import (
    COMP_GZIP,
    ERROR_HINTS,
    FLAG_LAST_MASK,
    FLAG_LAST_NO_SEQ,
    MSG_AUDIO_ONLY,
    MSG_FULL_REQUEST,
    SERIAL_JSON,
    SERIAL_RAW,
    decode_frame,
    encode_frame,
)

logger = logging.getLogger(__name__)

DEFAULT_ASR_BASE = "wss://openspeech.bytedance.com"
DEFAULT_RESOURCE_ID = "volc.seedasr.sauc.duration"
DEFAULT_VARIANT = "bigmodel_async"

# 末包需要携带一小段音频（与阶段 1 探测一致：20ms 静音）
LAST_FRAME_AUDIO_MS = 20


class AsrError(Exception):
    """带可读原因的识别失败。"""


def _auth_headers(record: dict[str, Any]) -> dict[str, str]:
    if record.get("authMode") == "appAccess":
        return {
            "X-Api-App-Id": str(record.get("appId", "")),
            "X-Api-Access-Key": str(record.get("accessToken", "")),
        }
    return {"X-Api-Key": str(record.get("apiKey", ""))}


def build_config(record: dict[str, Any]) -> dict[str, Any]:
    """配置帧负载（官方文档 §配置帧）。"""
    return {
        "user": {"uid": "duet"},
        "audio": {"format": "pcm", "codec": "raw", "rate": 16000, "bits": 16, "channel": 1},
        "request": {
            "model_name": "bigmodel",
            "enable_itn": True,
            "enable_punc": True,
            "enable_ddc": True,
            "show_utterances": True,
            "enable_nonstream": (record.get("endpointVariant") or DEFAULT_VARIANT)
            == "bigmodel_async",
            "result_type": "full",
        },
    }


def _raise_for_error_frame(frame: dict[str, Any]) -> AsrError:
    code = int(frame["errorCode"])
    message = frame.get("errorMessage") or ""
    hint = ERROR_HINTS.get(code, "识别失败")
    return AsrError(f"识别服务返回 {code}（{hint}）：{message}".rstrip("："))


class AsrStream:
    """一次识别会话：写队列保序发帧，读任务持续收帧。"""

    def __init__(self, ws) -> None:
        self._ws = ws
        self.partial_text: str = ""
        self.definite_text: str = ""
        self.error: str | None = None
        self._final_text: str | None = None
        self._final_event: asyncio.Event = asyncio.Event()
        self._last_sent = False
        self._closed = False
        self._outq: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._writer: asyncio.Task[None] = asyncio.create_task(self._write_loop())
        self._reader: asyncio.Task[None] = asyncio.create_task(self._read_loop())

    @classmethod
    async def connect(
        cls, record: dict[str, Any], *, open_timeout_s: float = 10.0
    ) -> AsrStream:
        base = (record.get("baseUrl") or DEFAULT_ASR_BASE).strip().rstrip("/")
        variant = record.get("endpointVariant") or DEFAULT_VARIANT
        path = f"/api/v3/sauc/{variant}"
        url = base if base.endswith(path) else base + path
        headers = {
            **_auth_headers(record),
            "X-Api-Resource-Id": record.get("resourceId") or DEFAULT_RESOURCE_ID,
            "X-Api-Request-Id": str(uuid.uuid4()),
            # 声明非序列模式：服务端按常规帧返回结果（实测缺此头会得到渐进截断帧流）
            "X-Api-Sequence": "-1",
        }
        try:
            ws = await websockets.connect(
                url, additional_headers=headers, open_timeout=open_timeout_s
            )
        except Exception as e:
            status = getattr(e, "status_code", None) or getattr(
                getattr(e, "response", None), "status_code", None
            )
            if status in (401, 403):
                raise AsrError(f"识别握手被拒绝（{status}）：密钥无效或未开通该资源") from e
            raise AsrError(f"识别连接失败：{type(e).__name__}: {e}") from e

        config = json.dumps(build_config(record), ensure_ascii=False).encode()
        config_frame = encode_frame(
            MSG_FULL_REQUEST, 0b0000, SERIAL_JSON, COMP_GZIP, gzip.compress(config)
        )
        stream = cls(ws)
        stream._outq.put_nowait(config_frame)
        return stream

    # ----------------------------- 出入口 -----------------------------

    def send(self, pcm: bytes) -> None:
        """转发一包音频；会话已结束时静默丢弃。"""
        if not self._closed:
            self._outq.put_nowait(
                encode_frame(MSG_AUDIO_ONLY, 0b0000, SERIAL_RAW, COMP_GZIP, gzip.compress(pcm))
            )

    async def finish(self, *, timeout_s: float = 10.0) -> str:
        """发送末包并等待最终文本；超时或失败抛 AsrError。"""
        if self._final_text is not None:
            return self._final_text
        if self.error:
            raise AsrError(self.error)
        self._last_sent = True
        silence = b"\x00" * (32 * LAST_FRAME_AUDIO_MS)  # 16kHz 16bit 单声道 20ms
        self._outq.put_nowait(
            encode_frame(
                MSG_AUDIO_ONLY, FLAG_LAST_NO_SEQ, SERIAL_RAW, COMP_GZIP, gzip.compress(silence)
            )
        )
        try:
            await asyncio.wait_for(self._final_event.wait(), timeout=timeout_s)
        except TimeoutError as e:
            if self.error is None:
                self.error = "等待识别结果超时"
            raise AsrError("等待识别结果超时") from e
        if self._final_text is None:
            raise AsrError(self.error or "识别未返回文本")
        return self._final_text

    async def close(self) -> None:
        """放弃本会话（finish 后调用是安全的幂等操作）。"""
        if self._closed:
            return
        self._closed = True
        self._outq.put_nowait(None)
        for task in (self._writer, self._reader):
            if not task.done():
                task.cancel()
        try:
            await self._ws.close()
        except Exception:  # noqa: BLE001 - 关闭失败无需上抛
            pass

    # ----------------------------- 内部 -----------------------------

    def _set_error(self, message: str) -> None:
        if self.error is None:
            self.error = message
        self._final_event.set()

    def _set_final(self, text: str) -> None:
        if self._final_text is None:
            self._final_text = text
        self._final_event.set()

    async def _write_loop(self) -> None:
        try:
            while True:
                frame = await self._outq.get()
                if frame is None:
                    return
                await self._ws.send(frame)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if not self._closed:
                self._set_error(f"识别音频发送失败：{e}")

    async def _read_loop(self) -> None:
        try:
            while True:
                raw = await self._ws.recv()
                if isinstance(raw, str):
                    raw = raw.encode()
                try:
                    frame = decode_frame(raw)
                except Exception as e:  # noqa: BLE001 - 坏帧按错误处理
                    self._set_error(f"识别响应帧解析失败：{e}")
                    return
                if "errorCode" in frame:
                    self._set_error(str(_raise_for_error_frame(frame)))
                    return
                if frame.get("partial"):
                    # 渐进截断帧：不含可用结果，忽略
                    continue
                self._absorb(frame.get("payload"))
                if frame.get("flags", 0) & FLAG_LAST_MASK:
                    # 最后一包（真实服务 flags=0011，含最终完整文档）：结果到此为止
                    self._set_final(self.partial_text)
                    return
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # 服务端在末包后正常关闭：若已有文本则视为最终结果，否则报错
            if self._last_sent and self.partial_text:
                self._set_final(self.partial_text)
            elif not self._closed:
                self._set_error(f"识别连接中断：{type(e).__name__}: {e}")

    def _absorb(self, payload: Any) -> None:
        if not isinstance(payload, dict):
            return
        result = payload.get("result")
        if not isinstance(result, dict):
            return
        text = str(result.get("text") or "")
        if text:
            self.partial_text = text
        utterances = result.get("utterances")
        if isinstance(utterances, list):
            definite = [u for u in utterances if isinstance(u, dict) and u.get("definite")]
            if definite and definite[-1].get("text"):
                self.definite_text = str(definite[-1].get("text"))
        # 最终结果的收尾由结束序号帧或服务端关连接触发（见 _read_loop）
