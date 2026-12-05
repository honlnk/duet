"""阶段 7：房间语音合成推送测试（注入假合成，不调真实服务）。

覆盖：AI 展示逐句推送音频块、用户当值不合成、语速随阶段变化、
合成失败写事件且文字照常展示、audio_sync 从句边界重推、暂停取消合成任务。
"""

from __future__ import annotations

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


@pytest.fixture()
def tts_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    game_store.reset_for_test()
    provider_store.add_connection(
        "text",
        {"name": "假文字", "baseUrl": "https://fake.llm/v1", "apiKey": "sk", "model": "m"},
    )
    provider_store.add_connection(
        "tts",
        {"name": "假合成", "apiKey": "tts-key", "generation": "3.0"},
    )
    provider_store.set_default_connection("tts")

    def scripted_llm():
        async def call(messages, temperature, max_tokens, thinking="off"):
            system = messages[0]["content"] if messages else ""
            if "主持人" in system:
                return "（主持词）感谢各位观众。", {"input_tokens": 10}
            name = "正方一辩" if "正方一辩" in system else "辩手"
            # 三句，验证逐句推送
            return f"{name}先立框架。再摆论据。最后收束。", {"input_tokens": 20}

        return call

    room_mod._default_llm = scripted_llm
    # F-03：选人调用替换为脚本替身（固定提交 con-1，不连真实服务）
    from testkit_room import install_fake_pick

    install_fake_pick(monkeypatch, "con-1")

    room_mod.VIEWER_LOST_TIMEOUT_S = 60

    calls: list[dict] = []

    async def fake_synthesize(record, text, voice_id, speed_ratio=1.0):
        calls.append(
            {
                "text": text,
                "voice": voice_id,
                "speed": speed_ratio,
                "generation": record.get("generation"),
            }
        )
        return b"\x01\x00" * 240  # 240 样本 = 10ms @24kHz

    monkeypatch.setattr(room_mod, "_synthesize_sentence", fake_synthesize)
    library_store.seed_builtins()
    with TestClient(create_app()) as client:
        yield client, calls
    game_store.reset_for_test()
    reset_config()


@contextmanager
def _create_and_display(client: TestClient, game_box: dict):
    resp = client.post("/api/games", json={"presetId": "debate-4v4-demo"})
    game_id = resp.json()["gameId"]
    game_box["id"] = game_id
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        cmd = None
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command":
                cmd = msg
                break
        if cmd is None:
            raise AssertionError("没等到展示指令")
        yield ws, cmd


def _wait_calls(calls: list, n: int, timeout_s: float = 3.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline and len(calls) < n:
        time.sleep(0.02)


def test_ai_display_pushes_audio_chunks_per_sentence(tts_client):
    """AI 展示逐句推送；句数与文本一致；音色按连接代际。"""
    client, calls = tts_client
    box: dict = {}
    with _create_and_display(client, box) as (ws, cmd):
        assert cmd["roleId"] == "pro-1"
        session = room_mod.hub.get_session(box["id"])
        assert session is not None
        _wait_calls(calls, 3)
        assert len(calls) == 3, f"应逐句合成 3 句，实际 {len(calls)}"
        assert calls[0]["text"].endswith("先立框架。")
        assert calls[0]["voice"]  # 3.0 代音色
        assert calls[0]["generation"] == "3.0"
        # 音频块广播到页面
        ws.send_text(json.dumps({"type": "display_started"}))
        got = []
        for _ in range(30):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "audio_chunk":
                got.append(msg)
            if len(got) >= 3:
                break
        assert [m["sentence"] for m in got] == [0, 1, 2]
        assert all(m["roleId"] == "pro-1" for m in got)
        assert all(m["durationMs"] > 0 for m in got)


def test_user_role_not_synthesized(tts_client):
    """用户当值角色的展示不合成（7.6）。"""
    client, calls = tts_client
    box: dict = {}
    with _create_and_display(client, box) as (ws, _):
        session = room_mod.hub.get_session(box["id"])
        assert session is not None
        _wait_calls(calls, 3)
        ws.send_text(json.dumps({"type": "takeover", "roleId": "con-1"}))
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        deadline = time.time() + 3
        while time.time() < deadline and session.engine.current_actor() != "con-1":
            time.sleep(0.02)
        assert session.engine.controller_of_actor() == "user"
        before = len(calls)
        time.sleep(0.3)
        assert len(calls) == before  # con-1 轮到期间无新合成


def test_speed_follows_stage(tts_client):
    """语速倍率随阶段语速（9.2：阶段语速 ÷ 240，开篇 240 → 1.0）。"""
    client, calls = tts_client
    box: dict = {}
    with _create_and_display(client, box) as (_, __):
        _wait_calls(calls, 3)
    assert len(calls) == 3
    assert all(abs(c["speed"] - 1.0) < 0.01 for c in calls[:3])


def test_tts_failure_writes_event_and_text_continues(tts_client, monkeypatch):
    """合成失败：写公开事件、展示与流水线照常（7.5）。"""
    client, calls = tts_client
    box: dict = {}
    with _create_and_display(client, box) as (ws, _):
        session = room_mod.hub.get_session(box["id"])
        assert session is not None
        _wait_calls(calls, 3)  # pro-1 的三句用原假合成完成

        async def boom(record, text, voice_id, speed_ratio=1.0):
            raise RuntimeError("上游 500")

        monkeypatch.setattr(room_mod, "_synthesize_sentence", boom)
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        got_error = None
        con1_display = False
        for _ in range(60):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command" and msg.get("roleId") == "con-1":
                con1_display = True
            if msg.get("type") == "event" and msg["event"]["type"] == "error":
                got_error = msg["event"]
                break
            if msg.get("type") == "display_command":
                ws.send_text(json.dumps({"type": "display_started"}))
                ws.send_text(json.dumps({"type": "display_ended"}))
        assert con1_display, "con-1 展示照常"
        assert got_error is not None and got_error["payload"]["where"] == "tts"
        assert session.engine.status == "running"


def test_audio_sync_resynthesizes_from_sentence(tts_client):
    """audio_sync：从指定句边界重新合成剩余句子（7.4）。"""
    client, calls = tts_client
    box: dict = {}
    with _create_and_display(client, box) as (ws, _):
        _wait_calls(calls, 3)
        assert len(calls) == 3
        calls.clear()
        ws.send_text(json.dumps({"type": "audio_sync", "sentence": 1}))
        _wait_calls(calls, 2)
        assert len(calls) == 2  # 只合成第 1、2 句
        assert calls[0]["text"].endswith("再摆论据。")
        assert calls[1]["text"].endswith("最后收束。")


def test_pause_cancels_tts_task(tts_client):
    """暂停冻结合成推送；恢复后 audio_sync 续推（7.4）。"""
    client, calls = tts_client
    box: dict = {}
    with _create_and_display(client, box) as (ws, _):
        session = room_mod.hub.get_session(box["id"])
        assert session is not None
        _wait_calls(calls, 3)
        ws.send_text(json.dumps({"type": "pause"}))
        deadline = time.time() + 2
        while time.time() < deadline and session.engine.status != "paused":
            time.sleep(0.02)
        assert session.engine.status == "paused"
        count_at_pause = len(calls)
        time.sleep(0.3)
        assert len(calls) == count_at_pause  # 冻结后不再合成
        ws.send_text(json.dumps({"type": "resume"}))
        deadline = time.time() + 2
        while time.time() < deadline and session.engine.status != "running":
            time.sleep(0.02)
        ws.send_text(json.dumps({"type": "audio_sync", "sentence": 2}))
        _wait_calls(calls, count_at_pause + 1)
        assert len(calls) > count_at_pause
