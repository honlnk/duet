"""F-01 的后端一半：展示编号与每句起止位置。

页面的音频时序修复靠这两样：编号用来判断「还是同一条展示」，状态更新不再把展示
重启一遍；句子位置与语音合成同源，页面照着它揭示文字、不再自己切句，句子序号
两边才对得上。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from duet_langgraph.ai import tts
from duet_langgraph.config import reset_config
from duet_langgraph.main import create_app
from duet_langgraph.store import games as game_store
from duet_langgraph.store import library as library_store
from duet_langgraph.store import providers as provider_store
from duet_langgraph.ws import room as room_mod

SPEECH = "号发言：我们主张稳步推进，兼顾当下与长远。"


@pytest.fixture()
def f01_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    game_store.reset_for_test()
    provider_store.add_connection(
        "text",
        {"name": "假文字", "baseUrl": "https://fake.llm/v1", "apiKey": "sk", "model": "m"},
    )
    library_store.seed_builtins()

    def fake_pick(session, role_id):
        async def call(messages, temperature, max_tokens, thinking, tools):
            return {
                "content": "",
                "tool_calls": [
                    {"function": {"name": "assign_next", "arguments": '{"roleId": "con-1"}'}}
                ],
            }

        return call

    monkeypatch.setattr(room_mod, "pick_llm_for_role", fake_pick)
    with TestClient(create_app()) as client:
        yield client
    game_store.reset_for_test()
    reset_config()


def _numbered_llm(counter: dict[str, int]):
    """发言按调用次序编号：从文本就能看出它是第几次生成的。"""

    async def call(messages, temperature, max_tokens, thinking="off"):
        system = messages[0]["content"] if messages else ""
        if "主持人" in system:
            return "（主持词）感谢各位观众。", {"input_tokens": 10}
        counter["n"] += 1
        return f"第{counter['n']}{SPEECH}", {"input_tokens": 20}

    return call


def _game(client: TestClient) -> str:
    resp = client.post("/api/games", json={"presetId": "debate-4v4-demo"})
    return resp.json()["gameId"]


def _ws(client: TestClient, game_id: str):
    return client.websocket_connect(f"/ws/room/{game_id}")


def _js_slices(text: str, sentences: list[list[int]]) -> list[str]:
    """按页面的语义切片：位置是 UTF-16 代码单元下标。"""
    data = text.encode("utf-16-le")
    return [data[2 * s : 2 * e].decode("utf-16-le") for s, e in sentences]


def _next(ws, pred, limit: int = 120) -> dict:
    for _ in range(limit):
        msg = json.loads(ws.receive_text())
        if pred(msg):
            return msg
    raise AssertionError("等不到预期的消息")


def test_sentence_offsets_slice_to_the_synthesized_sentences():
    """下发的位置按 UTF-16 代码单元计，按页面语义切片正好是送去合成的那一句。"""
    texts = [
        "你好。世界！真的吗？",
        "第一句。" + "长" * 450,  # 超长尾巴按 200 字硬切，页面自己切不出这些边界
        "😀你好。世界𠀋！",  # 基本平面以外的字符在页面占两个单元
        "第一句。\n\n  第二句。  ",
        "没有句末标点",
        "",
    ]
    for text in texts:
        parts = tts.split_sentences(text)
        offsets = tts.sentence_offsets(text)
        assert isinstance(offsets, list) and all(isinstance(span, list) for span in offsets)
        assert _js_slices(text, offsets) == parts


def test_display_command_and_snapshot_carry_display_seq(f01_client, monkeypatch):
    """每条展示一个递增编号；展示指令和快照带着同一份编号与句子位置。"""
    counter = {"n": 0}
    monkeypatch.setattr(room_mod, "_default_llm", lambda: _numbered_llm(counter))
    game_id = _game(f01_client)
    with _ws(f01_client, game_id) as ws:
        ws.receive_text()  # 连接建立时的首条快照
        ws.send_text(json.dumps({"type": "start"}))
        first = _next(ws, lambda m: m.get("type") == "display_command")
        assert first["displaySeq"] == 1
        assert _js_slices(first["text"], first["sentences"]) == tts.split_sentences(first["text"])

        # 展示进行中新开一个连接：首条快照里是同一条展示（断线重连据此续播）
        with _ws(f01_client, game_id) as ws2:
            snap = json.loads(ws2.receive_text())
            assert snap["displaying"]["displaySeq"] == 1
            assert snap["displaying"]["sentences"] == first["sentences"]

        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        second = _next(ws, lambda m: m.get("type") == "display_command")
        assert second["displaySeq"] == 2
        assert second["text"] != first["text"]
        assert _js_slices(second["text"], second["sentences"]) == tts.split_sentences(
            second["text"]
        )


def test_user_speech_display_gets_its_own_seq(f01_client, monkeypatch):
    """用户发言的纯文字展示也是一条新展示：编号接着涨，句子位置照发。"""
    counter = {"n": 0}
    monkeypatch.setattr(room_mod, "_default_llm", lambda: _numbered_llm(counter))
    game_id = _game(f01_client)
    session = room_mod.hub.get_session(game_id)
    text = "我方先立底线。再谈速度，谢谢大家"
    with _ws(f01_client, game_id) as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        ws.send_text(json.dumps({"type": "takeover", "roleId": "pro-1"}))
        _next(ws, lambda m: m.get("type") == "game_update" and m["controller"] == "user")
        seq_before = session.display_seq
        ws.send_text(json.dumps({"type": "submit_speech", "text": text}))
        echo = _next(ws, lambda m: m.get("type") == "display_command" and m.get("userSpeech"))
        assert echo["displaySeq"] == seq_before + 1
        assert echo["text"] == text
        assert _js_slices(echo["text"], echo["sentences"]) == tts.split_sentences(text)
