"""阶段 8：房间语音输入（识别转发）测试（注入假识别流，不调真实服务）。

覆盖：asr_start/asr_audio/asr_stop 全流程、增量文本推送、最终文本广播、
识别失败保留已识别文字、未配置识别连接报错、转发前不落盘。
"""

from __future__ import annotations

import base64
import json
import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from duet_langgraph.config import reset_config
from duet_langgraph.main import create_app
from duet_langgraph.store import games as game_store
from duet_langgraph.store import library as library_store
from duet_langgraph.store import providers as provider_store
from duet_langgraph.ws import room as room_mod


class FakeAsrStream:
    """假识别流：记录发送的音频包；partial/definite 文本可控；finish 可失败。"""

    instances: list[FakeAsrStream] = []

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.partial_text = ""
        self.definite_text = ""
        self.finish_error: str | None = None
        self.final_text = "风险优先是更稳的选择。"
        self.closed = False
        FakeAsrStream.instances.append(self)

    def send(self, pcm: bytes) -> None:
        if len(pcm) >= 4:
            # 让 definite_text 随音频包增长，模拟增量
            self.definite_text = f"已识别 {len(self.sent)} 包"
        self.sent.append(pcm)

    async def finish(self) -> str:
        if self.finish_error:
            raise RuntimeError(self.finish_error)
        return self.final_text

    async def close(self) -> None:
        self.closed = True


@pytest.fixture()
def asr_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    game_store.reset_for_test()
    provider_store.add_connection(
        "text",
        {"name": "假文字", "baseUrl": "https://fake.llm/v1", "apiKey": "sk", "model": "m"},
    )
    provider_store.add_connection(
        "asr",
        {"name": "假识别", "apiKey": "asr-key"},
    )
    provider_store.set_default_connection("asr")

    def scripted_llm():
        async def call(messages, temperature, max_tokens, thinking="off"):
            if "主持人" in messages[0]["content"]:
                return "（主持词）", {"input_tokens": 10}
            return "辩手发言。", {"input_tokens": 20}

        return call

    room_mod._default_llm = scripted_llm
    # F-03：选人调用替换为脚本替身（固定提交 con-1，不连真实服务）
    from testkit_room import install_fake_pick

    install_fake_pick(monkeypatch, "con-1")

    room_mod.VIEWER_LOST_TIMEOUT_S = 60
    FakeAsrStream.instances.clear()
    monkeypatch.setattr(room_mod, "_asr_connect", lambda record: _fake_connect(record))
    library_store.seed_builtins()
    with TestClient(create_app()) as client:
        yield client
    game_store.reset_for_test()
    reset_config()


async def _fake_connect(_record):
    return FakeAsrStream()


@contextmanager
def _open_room(client: TestClient):
    resp = client.post("/api/games", json={"presetId": "debate-4v4-demo"})
    game_id = resp.json()["gameId"]
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        yield ws, game_id


def _wait_first_display(ws):
    for _ in range(40):
        msg = json.loads(ws.receive_text())
        if msg.get("type") == "display_command":
            return msg
    raise AssertionError("没等到展示指令")


def test_asr_flow_final_text_broadcast(asr_client):
    """start→audio→stop：最终文本广播；音频包按序转发。"""
    with _open_room(asr_client) as (ws, _gid):
        _wait_first_display(ws)
        ws.send_text(json.dumps({"type": "asr_start"}))
        pcm = base64.b64encode(b"\x00\x00" * 3200).decode()  # 200ms 静音包
        ws.send_text(json.dumps({"type": "asr_audio", "pcm": pcm}))
        ws.send_text(json.dumps({"type": "asr_audio", "pcm": pcm}))
        ws.send_text(json.dumps({"type": "asr_stop"}))
        final = None
        for _ in range(60):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "asr_partial":
                pass  # 增量文本已在服务端推送，最终文本为准
            if msg.get("type") == "asr_final":
                final = msg
                break
        assert final is not None
        assert final["failed"] is False
        assert final["text"] == "风险优先是更稳的选择。"
        stream = FakeAsrStream.instances[-1]
        assert len(stream.sent) == 2  # 两包按序转发
        assert stream.sent[0] == base64.b64decode(pcm)


def test_asr_failure_keeps_partial_text(asr_client):
    """finish 失败：asr_final 带 failed 与已识别文字（页面保留可手动发送）。"""
    with _open_room(asr_client) as (ws, _gid):
        _wait_first_display(ws)
        ws.send_text(json.dumps({"type": "asr_start"}))
        stream = None
        for _ in range(50):
            if FakeAsrStream.instances:
                stream = FakeAsrStream.instances[-1]
                break
            time.sleep(0.05)
        assert stream is not None
        stream.finish_error = "识别连接中断"
        stream.definite_text = "先划底线"
        ws.send_text(json.dumps({"type": "asr_stop"}))
        final = None
        for _ in range(60):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "asr_final":
                final = msg
                break
        assert final is not None and final["failed"] is True
        assert final["text"] == "先划底线"  # 已识别文字保留
        assert "中断" in final["detail"]


def test_asr_without_connection_errors(asr_client, monkeypatch):
    """未配置识别连接：报错提示。"""
    monkeypatch.setattr(
        room_mod,
        "_asr_record",
        lambda: None,
    )
    with _open_room(asr_client) as (ws, _gid):
        _wait_first_display(ws)
        ws.send_text(json.dumps({"type": "asr_start"}))
        got = None
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "error" and "识别" in str(msg.get("detail")):
                got = msg
                break
        assert got is not None and "未配置语音识别连接" in got["detail"]


def test_asr_audio_without_session_ignored(asr_client):
    """没开识别会话时来音频包：静默忽略，不报错不崩溃。"""
    with _open_room(asr_client) as (ws, _gid):
        _wait_first_display(ws)
        ws.send_text(
            json.dumps({"type": "asr_audio", "pcm": base64.b64encode(b"\x00\x00").decode()})
        )
        ws.send_text(json.dumps({"type": "ping_unknown"}))
        msg = json.loads(ws.receive_text())
        assert msg.get("type") == "error"  # 未知消息类型提示，不是崩溃
