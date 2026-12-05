"""阶段 11：后台复盘数据与记忆补全测试。

覆盖：重启后角色记忆按事件流重建、压缩摘要落库与恢复、角色可见视角接口、
对局详情（阵营/角色/阶段/统计）、删除对局时指令与记忆摘要一并清理。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from duet_langgraph.config import reset_config
from duet_langgraph.engine.core import GameEvent, VerdictState
from duet_langgraph.main import create_app
from duet_langgraph.store import games as game_store
from duet_langgraph.store import library as library_store
from duet_langgraph.store import providers as provider_store
from duet_langgraph.ws import room as room_mod


@pytest.fixture()
def p11_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    game_store.reset_for_test()
    provider_store.add_connection(
        "text",
        {"name": "假文字", "baseUrl": "https://fake.llm/v1", "apiKey": "sk", "model": "m"},
    )

    def scripted_llm():
        async def call(messages, temperature, max_tokens, thinking="off"):
            system = messages[0]["content"] if messages else ""
            if "第一人称概括" in system:
                return "（摘要）我方主张稳步推进，兼顾效率与风险。", {"input_tokens": 15}
            if "主持人" in system:
                return "（主持词）", {"input_tokens": 10}
            return "我方观点陈述：稳步推进，兼顾当下与长远。" * 2, {"input_tokens": 20}

        return call

    monkeypatch.setattr(room_mod, "_default_llm", scripted_llm)
    # F-03：选人调用替换为脚本替身（固定提交 con-1，不连真实服务）
    from testkit_room import install_fake_pick

    install_fake_pick(monkeypatch, "con-1")

    monkeypatch.setattr(room_mod, "VIEWER_LOST_TIMEOUT_S", 60)

    async def fake_conductor_query(**kwargs):
        from langchain_core.messages import AIMessage

        return list(kwargs["messages"]) + [AIMessage(content="好的。")]

    monkeypatch.setattr(room_mod, "_conductor_query", fake_conductor_query)
    library_store.seed_builtins()
    with TestClient(create_app()) as client:
        yield client
    game_store.reset_for_test()
    reset_config()


def _create_game(client: TestClient, preset_id: str = "debate-4v4-demo") -> str:
    resp = client.post("/api/games", json={"presetId": preset_id})
    assert resp.status_code == 200, resp.text
    return resp.json()["gameId"]


def _first_speech(client: TestClient, game_id: str) -> tuple[str, str]:
    """开局并提交第一条发言；返回 (角色 id, 发言文本)。"""
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        cmd = None
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command":
                cmd = msg
                break
        assert cmd is not None
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        return str(cmd["roleId"]), str(cmd["text"])


def test_memory_rebuild_and_role_perspective(p11_client):
    """重启恢复：记忆从事件流重建；角色视角接口给出消息/关键事实/摘要。"""
    game_id = _create_game(p11_client)
    role_id, text = _first_speech(p11_client, game_id)
    assert role_id == "pro-1"

    # 模拟进程重启：丢掉内存会话，从库恢复
    room_mod.hub.sessions.pop(game_id, None)
    session = room_mod.hub.get_session(game_id)
    assert session is not None
    own = session.memory.memory_of("pro-1")
    assert any(m.role == "assistant" and text in m.content for m in own.messages)
    other = session.memory.memory_of("con-1")
    assert any(m.role == "user" and "正方一辩" in m.content for m in other.messages)

    view = p11_client.get(f"/api/games/{game_id}/roles/pro-1")
    assert view.status_code == 200
    payload = view.json()
    assert payload["role"]["id"] == "pro-1"
    assert payload["role"]["factionName"] == "正方"
    assert any(m["role"] == "assistant" and text in m["content"] for m in payload["messages"])
    assert payload["summary"] == ""
    assert payload["keyFacts"]["stage"]
    assert payload["keyFacts"]["totalMessages"] >= 1

    detail = p11_client.get(f"/api/games/{game_id}")
    assert detail.status_code == 200
    data = detail.json()
    assert data["factions"] and data["roles"]
    assert data["roles"][0]["duty"]


def test_compression_persist_restore_and_view(p11_client):
    """容量压缩：摘要落库；重启后恢复摘要并丢弃已摘要的早期消息。"""
    game_id = _create_game(p11_client)
    session = room_mod.hub.get_session(game_id)
    assert session is not None
    session.memory.context_window = 120
    session.memory.compression_ratio = 0.5  # 阈值 60
    session.memory.protect_recent = 2
    events = [
        GameEvent(
            seq=i,
            type="host_message",
            source="conductor",
            visibility="public",
            payload={"text": f"主持第 {i} 句，这是一段足够长的测试文本用于触发压缩。"},
            ts=i,
        )
        for i in range(1, 6)
    ]
    session.memory.commit_events(events)
    game_store.save_events(game_id, [e.to_dict() for e in events])

    async def summarize(_role_id: str, transcript: str) -> str:
        return "（摘要）我方主张稳步推进，兼顾效率与风险。"

    ok = asyncio.run(session.memory.compress_async("pro-1", summarize=summarize))
    assert ok
    mem = session.memory.memory_of("pro-1")
    assert mem.summary.startswith("（摘要）")
    assert len(mem.messages) == 2
    game_store.save_role_memory(
        game_id, "pro-1", summary=mem.summary, summarized_count=mem.last_summarized_count
    )

    # 重启恢复：事件重建 + 摘要覆盖的消息丢弃
    room_mod.hub.sessions.pop(game_id, None)
    restored = room_mod.hub.get_session(game_id)
    assert restored is not None
    mem2 = restored.memory.memory_of("pro-1")
    assert mem2.summary.startswith("（摘要）")
    assert len(mem2.messages) == 2

    view = p11_client.get(f"/api/games/{game_id}/roles/pro-1").json()
    assert view["summary"].startswith("（摘要）")
    assert view["keyFacts"]["compressed"] is True


def test_verdict_announce_uses_confirmed_winner(p11_client, monkeypatch):
    """宣布词提示必须使用已确认裁决的胜方（而不是尚未写入的 engine.winner）。"""
    game_id = _create_game(p11_client)
    session = room_mod.hub.get_session(game_id)
    assert session is not None
    session.engine.verdict = VerdictState(winner="con", reason="反方更稳", status="confirmed")
    captured: dict[str, str] = {}

    async def fake_llm(messages, temperature, max_tokens, thinking="off"):
        captured["task"] = messages[-1]["content"]
        return "本场胜方是反方，感谢双方辩手。", {"input_tokens": 5}

    monkeypatch.setattr(room_mod, "_default_llm", lambda: fake_llm)
    text = asyncio.run(room_mod.run_hosting_turn(session, "verdict_announce"))
    assert text is not None and "反方" in text
    assert "反方" in captured["task"]


def test_archived_detail_and_delete_cleanup(p11_client):
    """结束后的详情可复盘；删除时指令、角色摘要一并清理。"""
    game_id = _create_game(p11_client)
    session = room_mod.hub.get_session(game_id)
    assert session is not None
    event = session.engine.end("user_request")
    session.persist([event])
    game_store.save_directive(game_id=game_id, text="测试指令", target="all", expiry_kind="manual")
    game_store.save_role_memory(game_id, "pro-1", summary="摘要", summarized_count=1)

    room_mod.hub.sessions.pop(game_id, None)
    detail = p11_client.get(f"/api/games/{game_id}")
    assert detail.status_code == 200
    data = detail.json()
    assert data["status"] == "ended"
    assert data["statistics"] is not None
    assert data["statistics"]["roles"]
    assert data["directivesAll"] and data["directivesAll"][0]["text"] == "测试指令"

    resp = p11_client.delete(f"/api/games/{game_id}")
    assert resp.status_code == 200
    assert game_store.load_game(game_id) is None
    assert game_store.list_directives(game_id, status=None) == []
    assert game_store.load_role_memories(game_id) == {}
