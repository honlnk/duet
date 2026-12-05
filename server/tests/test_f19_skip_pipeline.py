"""F-19 回归：跳过行动 / 切换阶段时，作废还没提交的发言。

后端包验收（2026-12-06）发现：被跳过的角色正在生成或已暂存的发言不作废时，
它照常下发展示，页面上报展示开始后被记到「当前行动者」——也就是下一位——
头上：事件流、角色记忆、额度全部张冠李戴，下一位自己的发言被顶掉。

- 生成中跳过：被跳过的发言不再出现，下一位的发言记在下一位头上；
- 已暂存时跳过（上一句在展示、下一句已预生成）：被跳过的发言不再出现；
- 生成中切阶段：旧阶段的发言不混进新阶段；
- 没有在途发言时切阶段：新阶段照常开始推进（此前漏了推进，会卡住）；
- 提交点校验：行动权已不在展示角色手里时不提交，残留的暂存作废。
"""

from __future__ import annotations

import asyncio
import copy

import pytest
from fastapi.testclient import TestClient

from duet_langgraph.config import reset_config
from duet_langgraph.engine.core import EngineError
from duet_langgraph.main import create_app
from duet_langgraph.store import games as game_store
from duet_langgraph.store import library as library_store
from duet_langgraph.store import providers as provider_store
from duet_langgraph.ws import conductor_tools
from duet_langgraph.ws import room as room_mod

SPEECH = "号发言：我们主张稳步推进，兼顾当下与长远。"


@pytest.fixture()
def f19_client(tmp_path, monkeypatch):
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


def _numbered_llm(counter: dict[str, int], delay: float):
    """发言按调用次序编号：从文本就能看出它是第几次生成的。"""

    async def call(messages, temperature, max_tokens, thinking="off"):
        system = messages[0]["content"] if messages else ""
        if "主持人" in system:
            return "（主持词）感谢各位观众。", {"input_tokens": 10}
        counter["n"] += 1
        await asyncio.sleep(delay)
        return f"第{counter['n']}{SPEECH}", {"input_tokens": 20}

    return call


def _game(client: TestClient) -> str:
    resp = client.post("/api/games", json={"presetId": "debate-4v4-demo"})
    return resp.json()["gameId"]


def _tool(session, name: str):
    tools, _schemas = conductor_tools.build_conductor_tools(session, session.hub)
    return tools[name]


def _speeches(engine) -> list[tuple[str, str]]:
    return [(e.source, e.payload["text"]) for e in engine.events if e.type == "speech"]


def _event_types(engine, seq: int) -> list[str]:
    return [
        e.type
        for e in engine.events
        if e.seq > seq and e.type not in ("quota_reminder", "host_message")
    ]


def _start_to_first_actor(client: TestClient):
    """建局并走到开篇立论第一位（正方一辩），流水线尚未推进。"""
    game_id = _game(client)
    session = room_mod.hub.get_session(game_id)
    engine = session.engine
    engine.start()
    engine.host_complete("开场。")
    assert engine.current_actor() == "pro-1"
    return session


def test_skip_while_generating_discards_in_flight_speech(f19_client, monkeypatch):
    """正方一辩正在生成时跳过：这句不出现，反方一辩的发言记在反方一辩头上。"""
    session = _start_to_first_actor(f19_client)
    engine = session.engine
    counter = {"n": 0}
    monkeypatch.setattr(room_mod, "_default_llm", lambda: _numbered_llm(counter, 0.3))
    quota_before = copy.deepcopy(engine.quota)
    seq_before = engine.events[-1].seq

    async def scenario():
        await room_mod._advance_pipeline(session)  # 正方一辩的在途生成
        assert session.generate_role == "pro-1"
        await asyncio.sleep(0.05)
        tool = _tool(session, "skip_current_action")
        result = await tool.run(tool.args_schema(reason="验收回归", basis="user"))
        assert "已跳过 pro-1" in result
        # 旧发言没有留下暂存；在途任务取消后流水线没有卡住，已给反方一辩起生成
        assert session.staged is None
        assert session.generate_role == "con-1"
        await asyncio.wait_for(session.generate_task, 3)
        assert session.displaying["role_id"] == "con-1"
        shown = session.displaying["text"]
        await room_mod._cmd_display_started(session)
        return shown

    shown = asyncio.run(scenario())

    assert shown.startswith("第2号")  # 第 1 次生成的（正方一辩的）发言被丢弃
    assert _speeches(engine) == [("con-1", shown)]
    assert _event_types(engine, seq_before)[:2] == ["speech_skipped", "speech"]
    assert engine.quota["pro-1"] == quota_before["pro-1"]  # 被跳过的角色不扣额度
    assert engine.quota["con-1"] < quota_before["con-1"]


def test_skip_while_next_staged_discards_staged_speech(f19_client, monkeypatch):
    """上一句在展示、反方一辩已预生成时跳过：反方一辩这句不再出现，正方二辩照常。"""
    session = _start_to_first_actor(f19_client)
    engine = session.engine
    counter = {"n": 0}
    monkeypatch.setattr(room_mod, "_default_llm", lambda: _numbered_llm(counter, 0.0))
    quota_before = copy.deepcopy(engine.quota)

    async def scenario():
        await room_mod._advance_pipeline(session)
        await asyncio.wait_for(session.generate_task, 3)
        assert session.displaying["role_id"] == "pro-1"
        first = session.displaying["text"]
        await room_mod._cmd_display_started(session)  # 提交正方一辩；展示先不结束
        await asyncio.wait_for(session.generate_task, 3)  # 展示期间预生成反方一辩
        assert session.staged["role_id"] == "con-1"
        staged = session.staged["text"]
        assert staged != first

        tool = _tool(session, "skip_current_action")
        result = await tool.run(tool.args_schema(reason="验收回归", basis="user"))
        assert "已跳过 con-1" in result
        assert session.staged is None  # 反方一辩的暂存作废
        assert engine.stage().id == "cross"  # 立论阶段因此完成，主持过渡已跑完
        await room_mod._cmd_display_ended(session)  # 上一句展示结束
        await asyncio.wait_for(session.generate_task, 3)
        assert session.displaying["role_id"] == engine.current_actor()
        speaker = engine.current_actor()
        shown = session.displaying["text"]
        await room_mod._cmd_display_started(session)
        return first, speaker, shown

    first, speaker, shown = asyncio.run(scenario())

    assert speaker == "pro-2"
    assert shown.startswith("第3号")  # 第 2 次生成的（反方一辩的）发言被丢弃
    assert _speeches(engine) == [("pro-1", first), ("pro-2", shown)]
    assert engine.quota["con-1"] == quota_before["con-1"]  # 被跳过的角色不扣额度


def test_switch_stage_while_generating_discards_in_flight_speech(f19_client, monkeypatch):
    """正方一辩正在生成时切到总结陈词：立论不混进新阶段，新阶段第一位照常发言。"""
    session = _start_to_first_actor(f19_client)
    engine = session.engine
    counter = {"n": 0}
    monkeypatch.setattr(room_mod, "_default_llm", lambda: _numbered_llm(counter, 0.3))
    seq_before = engine.events[-1].seq

    async def scenario():
        await room_mod._advance_pipeline(session)
        assert session.generate_role == "pro-1"
        await asyncio.sleep(0.05)
        tool = _tool(session, "switch_stage")
        result = await tool.run(
            tool.args_schema(targetStageId="summary", reason="验收回归", basis="user")
        )
        assert "已切换到阶段「总结陈词」" in result
        assert engine.stage().id == "summary"
        first = engine.current_actor()
        assert first != "pro-1"
        assert session.staged is None
        assert session.generate_role == first  # 新阶段第一位已经开始生成
        await asyncio.wait_for(session.generate_task, 3)
        assert session.displaying["role_id"] == first
        shown = session.displaying["text"]
        await room_mod._cmd_display_started(session)
        return first, shown

    first, shown = asyncio.run(scenario())

    assert shown.startswith("第2号")  # 第 1 次生成的（立论阶段的）发言被丢弃
    assert _speeches(engine) == [(first, shown)]
    assert _event_types(engine, seq_before) == ["stage_entered", "speech"]


def test_switch_stage_without_in_flight_speech_starts_new_stage(f19_client, monkeypatch):
    """当前行动者由用户控制（没有在途发言）时切阶段：新阶段第一位立即开始生成。"""
    session = _start_to_first_actor(f19_client)
    engine = session.engine
    counter = {"n": 0}
    monkeypatch.setattr(room_mod, "_default_llm", lambda: _numbered_llm(counter, 0.0))
    engine.take_over("pro-1")  # 用户接管：流水线空闲
    assert session.staged is None and session.generate_task is None

    async def scenario():
        tool = _tool(session, "switch_stage")
        result = await tool.run(
            tool.args_schema(targetStageId="summary", reason="验收回归", basis="user")
        )
        assert "已切换到阶段「总结陈词」" in result
        assert engine.stage().id == "summary"
        assert session.generate_role == engine.current_actor()
        await asyncio.wait_for(session.generate_task, 3)
        assert session.staged["role_id"] == engine.current_actor()
        assert session.staged["text"].startswith("第1号")

    asyncio.run(scenario())


def test_commit_point_rejects_speech_of_non_current_actor(f19_client):
    """提交点校验：行动权已不在展示角色手里时不提交；暂停中的上报照旧由引擎拒绝。"""
    session = _start_to_first_actor(f19_client)
    engine = session.engine
    text = "还没提交的立论。"
    session.staged = {"role_id": "pro-1", "text": text, "truncated": False, "next_choice": None}
    session.displaying = {
        "role_id": "pro-1",
        "text": text,
        "boundary": 0,
        "next_choice": None,
        "user_speech": False,
    }
    session.displaying_committed = False

    async def scenario():
        engine.pause("user")
        with pytest.raises(EngineError):
            await room_mod._cmd_display_started(session)
        assert session.staged is not None  # 暂停只是延后：恢复后重新展示，暂存不丢
        engine.resume()
        engine.skip_action("模拟没走作废逻辑的路径")  # 行动权流转到反方一辩
        seq = engine.events[-1].seq
        await room_mod._cmd_display_started(session)
        assert [e.type for e in engine.events if e.seq > seq] == []  # 没有记到别人头上
        assert session.staged is None  # 残留的暂存作废
        assert session.displaying_committed is False

    asyncio.run(scenario())
    assert _speeches(engine) == []
