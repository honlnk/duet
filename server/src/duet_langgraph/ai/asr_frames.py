"""豆包流式语音识别的二进制帧编解码（官方协议 + 真实服务实测修订）。

帧布局（标准帧）：4 字节帧头 + 4 字节大端负载长度 + 负载。
帧头四个四位域（高到低）：
- 版本（0001）、帧头大小（0001，单位 4 字节）
- 消息类型（0001 完整请求、0010 仅音频、1001 服务端响应、1111 错误）
- 标志（0000 无序号；0001 有正序序号；0010 最后一包无序号；0011 最后一包带序号）
- 序列化（0000 原始、0001 JSON）；压缩（0000 无、0001 gzip）

真实服务实测（2026-12-05）修订：
- flags 为 0001/0011 的响应帧在帧头后多一个 4 字节序号字段，其后才是负载长度
  与负载；序号帧承载渐进增长直至完整的 JSON 文档（audio_info + result），
  flags=0011 的最后一包含最终完整结果。
- 显式按 UTF-8 解码，避免 json.loads 对字节串做 BOM 猜测误判成 UTF-32。
"""

from __future__ import annotations

import gzip
import json
from typing import Any

PROTO_VERSION = 0b0001
HEADER_SIZE = 0b0001

MSG_FULL_REQUEST = 0b0001
MSG_AUDIO_ONLY = 0b0010
MSG_FULL_RESPONSE = 0b1001
MSG_ERROR = 0b1111

FLAG_NONE = 0b0000
FLAG_POS_SEQ = 0b0001  # 有正序序列号（帧头后多一个 4 字节序号字段）
FLAG_LAST_NO_SEQ = 0b0010  # 最后一包（负包），无序列号
FLAG_LAST_POS_SEQ = 0b0011  # 最后一包（负包），带负序序列号
FLAG_HAS_SEQ_MASK = 0b0001  # 序号在帧头后的帧：0001 与 0011
FLAG_LAST_MASK = 0b0010  # 最后一包：0010 与 0011

SERIAL_RAW = 0b0000
SERIAL_JSON = 0b0001

COMP_NONE = 0b0000
COMP_GZIP = 0b0001

# 常见错误码的中文提示（附录 A.3）
ERROR_HINTS: dict[int, str] = {
    45000001: "参数无效",
    45000002: "空音频",
    45000081: "等包超时",
    45000151: "音频格式错误",
    55000031: "服务繁忙",
}


class FrameError(Exception):
    """帧行不规范或负载损坏。"""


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
            (PROTO_VERSION << 4) | HEADER_SIZE,
            (message_type << 4) | flags,
            (serialization << 4) | compression,
            0,
        )
    )
    return header + len(payload).to_bytes(4, "big") + payload


def decode_frame(data: bytes) -> dict[str, Any]:
    """解析一帧。

    - 错误帧返回 errorCode / errorMessage；
    - 响应帧返回 payload（JSON dict）与 sequence（无序号帧为 None）；
    - 最后一包（flags 带 0b0010）由调用方结合 is_last 判断。
    """
    if len(data) < 8:
        raise FrameError("帧长度不足")
    b0, b1, b2, _ = data[:4]
    version = b0 >> 4
    if version != PROTO_VERSION:
        raise FrameError(f"不支持的协议版本：{version}")
    message_type = b1 >> 4
    flags = b1 & 0x0F
    serialization = b2 >> 4
    compression = b2 & 0x0F
    # flags 为 0001/0011 时帧头后有 4 字节序号字段，再跟负载长度（官方 demo 布局）；
    # 其余帧 [4:8] 直接是负载长度
    has_seq = bool(flags & FLAG_HAS_SEQ_MASK)
    # 序号可能为负（最后一包），按有符号读取
    seq_field = int.from_bytes(data[4:8], "big", signed=True) if has_seq else None
    offset = 8 if has_seq else 4
    if len(data) < offset + 4:
        raise FrameError("帧长度不足")
    size = int.from_bytes(data[offset : offset + 4], "big")
    payload = data[offset + 4 : offset + 4 + size]
    if compression == COMP_GZIP and payload:
        try:
            payload = gzip.decompress(payload)
        except OSError as e:
            raise FrameError(f"负载解压失败：{e}") from e

    if message_type == MSG_ERROR:
        if len(payload) < 8:
            raise FrameError("错误帧长度不足")
        code = int.from_bytes(payload[:4], "big")
        msg_size = int.from_bytes(payload[4:8], "big")
        message = payload[8 : 8 + msg_size].decode("utf-8", errors="replace")
        return {
            "messageType": message_type,
            "flags": flags,
            "errorCode": code,
            "errorMessage": message,
        }

    if message_type == MSG_FULL_RESPONSE:
        out: dict[str, Any] = {
            "messageType": message_type,
            "flags": flags,
            "sequence": seq_field,
        }
        if not payload:
            out["payload"] = None
            return out
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as e:
            raise FrameError(f"负载不是合法 UTF-8：{e}") from e
        try:
            out["payload"] = json.loads(text)
        except json.JSONDecodeError:
            out["payload"] = None
            out["partial"] = True
        return out

    parsed: Any
    if serialization == SERIAL_JSON and payload:
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError as e:
            raise FrameError(f"负载不是合法 UTF-8：{e}") from e
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = text
        return {"messageType": message_type, "flags": flags, "payload": parsed}
    return {"messageType": message_type, "flags": flags, "payload": payload}
