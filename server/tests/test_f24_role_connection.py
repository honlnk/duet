"""F-24：角色指定文字连接（模型）与按连接取压缩阈值；设置角色模型/音色工具。

- 角色发言与压缩摘要都发到角色自己指定的连接；没指定用默认连接；
- 每个角色的压缩阈值取它实际使用连接的上下文窗口 × 压缩比；
- 设置角色模型：默认只改当前对局阵容；写回角色预设总是出确认卡片；
- 连接不存在 / 非文字类：报错且阵容不变；
- 重启后连接指定仍在（随对局阵容持久化）。
"""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import pytest
from fastapi.testclient import TestClient

from duet_langgraph.config import reset_config
from duet_langgraph.main import create_app
from duet_langgraph.store import games as game_store
from duet_langgraph.store import library as library_store
from duet_langgraph.store import providers as provider_store
from duet_langgraph.ws import conductor_tools
from duet_langgraph.ws import room as room_mod


@pytest.fixture()
def f24_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    game_store.reset_for_test()
    provider_store.add_connection(
        "text",
        {"name": "默认文字", "baseUrl": "https://default.llm/v1", "apiKey": "sk", "model": "m"},
    )
    library_store.seed_builtins()
    with TestClient(create_app()) as client:
        yield client
    game_store.reset_for_test()
    reset_config()


def _add_text_conn(conn_id_hint: str, window: int) -> str:
    item = provider_store.add_connection(
        "text",
        {
            "name": f"连接-{conn_id_hint}",
            "baseUrl": f"https://{conn_id_hint}.llm/v1",
            "apiKey": "sk-x",
            "model": f"model-{conn_id_hint}",
            "contextWindow": window,
        },
    )
    return item["id"]


def _preset_binding(slot: str, character_id: str) -> str:
    """以演示速战为骨架，把一个槽位绑到指定角色。"""
    import copy as copy_mod

    base = next(p for p in library_store.list_presets() if p["id"] == "debate-4v4-demo")
    preset = copy_mod.deepcopy(base)
    preset["id"] = f"preset-f24-{slot}"
    preset["name"] = f"F24-{slot}"
    for entry in preset["cast"]:
        if entry["slot"] == slot:
            entry["characterId"] = character_id
    library_store.save_preset(preset)
    return str(preset["id"])


def _make_game_with_connection(client: TestClient, conn_id: str, slot: str = "pro-1") -> str:
    char = {
        "id": f"char-f24-{slot}",
        "slot": slot,
        "name": "定制辩手",
        "style": "测试风格",
        "voices": {"3.0": "v3", "2.0": "v2"},
        "materialId": "portrait-zheng1",
        "connectionId": conn_id,
    }
    library_store.save_character(char)
    preset_id = _preset_binding(slot, char["id"])
    game_id = client.post("/api/games", json={"presetId": preset_id}).json()["gameId"]
    return game_id


def _tools(session, authorized: bool = False):
    tools, _schemas = conductor_tools.build_conductor_tools(
        session, session.hub, authorized=authorized
    )
    return tools


def _call(session, name: str, args: dict[str, Any], *, authorized: bool = False) -> str:
    tool = _tools(session, authorized=authorized)[name]
    return asyncio.run(tool.run(tool.args_schema(**args)))


def test_compression_threshold_follows_role_connection(f24_client):
    """窗口 2000 的角色推到 1600 触发压缩；默认连接的角色同样用量不触发。"""
    small = _add_text_conn("small", 2000)  # 阈值 2000 × 0.8 = 1600
    _add_text_conn("large", 100000)  # 阈值 80000
    game_id = _make_game_with_connection(f24_client, small, slot="pro-1")
    session = room_mod.hub.get_session(game_id)

    session.memory.memory_of("pro-1").est_input_tokens = 1600
    session.memory.memory_of("pro-2").est_input_tokens = 1600
    assert session.memory.needs_compression("pro-1") is True
    # pro-2 无自带连接（默认 256K 窗口）：同样用量不触发
    assert session.memory.needs_compression("pro-2") is False
    # 大窗口连接（100000）的角色：1600 远低于 80000 阈值
    game_id_b = _make_game_with_connection(f24_client, _add_text_conn("b", 100000), slot="con-1")
    session_b = room_mod.hub.get_session(game_id_b)
    session_b.memory.memory_of("con-1").est_input_tokens = 1600
    assert session_b.memory.needs_compression("con-1") is False


def test_role_requests_go_to_own_connection(f24_client, monkeypatch):
    """两个角色指定不同连接：发言请求与摘要请求都发到各自的连接。"""
    small = _add_text_conn("aaa", 2000)
    large = _add_text_conn("bbb", 100000)
    game_id_a = _make_game_with_connection(f24_client, small, slot="pro-1")
    game_id_b = _make_game_with_connection(f24_client, large, slot="con-1")
    session_a = room_mod.hub.get_session(game_id_a)
    session_b = room_mod.hub.get_session(game_id_b)

    seen: list[str] = []

    async def fake_llm_call(provider, messages, temperature, max_tokens, thinking=None):
        seen.append(str(provider.get("base_url")))
        return "生成的发言。", {"input_tokens": 10}

    monkeypatch.setattr(room_mod, "llm_call", fake_llm_call)

    asyncio.run(room_mod.generate_for_actor(session_a, "pro-1"))
    asyncio.run(room_mod.generate_for_actor(session_b, "con-1"))
    assert seen[-2] == "https://aaa.llm/v1"
    assert seen[-1] == "https://bbb.llm/v1"

    # 摘要请求同样走角色自己的连接：把 pro-1 推过阈值再生成（需有可压缩的历史消息）
    from duet_langgraph.memory.store import MemoryMessage

    seen.clear()
    mem = session_a.memory.memory_of("pro-1")
    for i in range(12):
        mem.messages.append(MemoryMessage(role="user", content=f"历史消息{i}" * 5, chars=50))
    mem.pending_chars = 600
    mem.est_input_tokens = 1600
    asyncio.run(room_mod.generate_for_actor(session_a, "pro-1"))
    assert seen[0] == "https://aaa.llm/v1"  # 第一条就是摘要调用
    assert mem.compress_count == 1


def test_set_role_model_in_game_only(f24_client):
    """用户明确要求（basis=user）：只改当前对局，角色库不动。"""
    small = _add_text_conn("s1", 2000)
    game_id = _make_game_with_connection(f24_client, _add_text_conn("z0", 5000), slot="pro-1")
    session = room_mod.hub.get_session(game_id)
    lib_before = copy.deepcopy(library_store.get_character("char-f24-pro-1"))

    result = _call(
        session,
        "set_role_model",
        {"roleId": "pro-1", "connectionId": small, "basis": "user"},
    )
    assert "已设为" in result
    assert session.cast["pro-1"]["connectionId"] == small
    assert library_store.get_character("char-f24-pro-1") == lib_before
    # 记忆阈值随新连接重设：1600 超过 2000×0.8
    session.memory.memory_of("pro-1").est_input_tokens = 1600
    assert session.memory.needs_compression("pro-1") is True


def test_set_role_model_write_back_needs_card(f24_client):
    """要求写回预设：指挥家提出 → 出确认卡片；同意后（授权重放）才写角色库。"""
    small = _add_text_conn("s2", 2000)
    game_id = _make_game_with_connection(f24_client, _add_text_conn("z1", 5000), slot="pro-1")
    session = room_mod.hub.get_session(game_id)

    result = _call(
        session,
        "set_role_model",
        {"roleId": "pro-1", "connectionId": small, "writeToPreset": True, "basis": "user"},
    )
    assert "确认卡片" in result
    assert session.cast["pro-1"]["connectionId"] != small  # 未同意不执行

    from duet_langgraph.store import games as game_store

    open_pending = game_store.list_open_pendings(game_id)
    assert open_pending and open_pending[-1]["kind"] == "tool_call"

    # 用户同意 → 授权重放执行（卡片里记录原始参数）
    result2 = _call(
        session,
        "set_role_model",
        {"roleId": "pro-1", "connectionId": small, "writeToPreset": True},
        authorized=True,
    )
    assert "已设为" in result2
    assert session.cast["pro-1"]["connectionId"] == small
    assert library_store.get_character("char-f24-pro-1")["connectionId"] == small


def test_set_role_model_unknown_connection(f24_client):
    """连接不存在：报错，阵容不变。"""
    game_id = _make_game_with_connection(f24_client, _add_text_conn("z2", 5000), slot="pro-1")
    session = room_mod.hub.get_session(game_id)
    before = copy.deepcopy(session.cast["pro-1"])

    result = _call(
        session,
        "set_role_model",
        {"roleId": "pro-1", "connectionId": "conn-not-exist", "basis": "user"},
    )
    assert "不存在" in result
    assert session.cast["pro-1"] == before

    # 非文字类连接同样拒绝
    tts = provider_store.add_connection(
        "tts", {"name": "假合成", "apiKey": "tk", "appId": "a", "accessToken": "t"}
    )
    result2 = _call(
        session,
        "set_role_model",
        {"roleId": "pro-1", "connectionId": tts["id"], "basis": "user"},
    )
    assert "不是文字类" in result2
    assert session.cast["pro-1"] == before


def test_set_role_voice_updates_cast(f24_client):
    """设置角色音色：改当前对局阵容；非法音色报错。"""
    game_id = _make_game_with_connection(f24_client, _add_text_conn("z3", 5000), slot="pro-1")
    session = room_mod.hub.get_session(game_id)

    result = _call(
        session,
        "set_role_voice",
        {"roleId": "pro-1", "voiceId": "multi_male_m191_v3_uranus_bigtts", "basis": "user"},
    )
    assert "已设为" in result
    assert session.cast["pro-1"]["voices"]["3.0"] == "multi_male_m191_v3_uranus_bigtts"

    bad = _call(
        session,
        "set_role_voice",
        {"roleId": "pro-1", "voiceId": "no-such-voice", "basis": "user"},
    )
    assert "音色不存在" in bad


def test_connection_persists_after_restart(f24_client):
    """重启后连接指定仍在（随对局阵容持久化），阈值也随连接恢复。"""
    small = _add_text_conn("keep", 2000)
    game_id = _make_game_with_connection(f24_client, small, slot="pro-1")
    session = room_mod.hub.get_session(game_id)
    before = copy.deepcopy(session.cast)

    room_mod.hub.sessions.pop(game_id)
    restored = room_mod.hub.get_session(game_id)
    assert restored.cast == before
    restored.memory.memory_of("pro-1").est_input_tokens = 1600
    assert restored.memory.needs_compression("pro-1") is True


def test_public_duty_enters_speech_prompt(f24_client):
    """公开角色定位进入发言提示的角色描述。"""
    char = {
        "id": "char-f24-duty",
        "slot": "pro-1",
        "name": "定制辩手",
        "style": "风格",
        "publicDuty": "理性派的科普作者",
        "voices": {"3.0": "v3", "2.0": "v2"},
        "materialId": "portrait-zheng1",
    }
    library_store.save_character(char)
    preset_id = _preset_binding("pro-1", char["id"])
    game_id = f24_client.post("/api/games", json={"presetId": preset_id}).json()["gameId"]
    session = room_mod.hub.get_session(game_id)
    brief = room_mod.build_brief(session, "pro-1")
    prompt = __import__(
        "duet_langgraph.ai.speaker", fromlist=["build_system_prompt"]
    ).build_system_prompt(brief, "四对四辩论")
    assert "公开人设定位：理性派的科普作者" in prompt
    # 快照的 cast 带公开定位（供前端小字/详情）
    snap = room_mod._snapshot_payload(session)
    cast = {c["roleId"]: c for c in snap["cast"]}
    assert cast["pro-1"]["publicDuty"] == "理性派的科普作者"
