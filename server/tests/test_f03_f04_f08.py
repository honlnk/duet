"""③ F-03 / F-04 / F-08：自由辩论选人（AI 工具提交式与用户待选）与低额提醒。

- F-03：候选多于 1 个时选人与发言并发、恰好一次调用；非法/失败重试与规则代选；
  暂存发言作废时选人结果一并丢弃；
- F-04：用户自由辩论发言后进入待选（15 秒倒计时）；点选合法立即流转、非法报错、
  到期规则代选；暂停挂起计时；交还/接管/重启立即代选；阶段完成不进入待选；
  待选字段随快照持久化；
- F-08：低额提醒进提示、不进记忆；每角色每额度池只提醒一次；新阶段重算。
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from duet_langgraph.ai import speaker
from duet_langgraph.config import reset_config
from duet_langgraph.engine.core import GameEngine
from duet_langgraph.main import create_app
from duet_langgraph.store import games as game_store
from duet_langgraph.store import library as library_store
from duet_langgraph.store import providers as provider_store
from duet_langgraph.ws import room as room_mod
from testkit_engine import standard_engine, standard_rules

USER_TEXT = "用户交锋发言。"


def _tool_msg(role_id: str) -> dict:
    return {
        "content": "",
        "tool_calls": [
            {"function": {"name": "assign_next", "arguments": json.dumps({"roleId": role_id})}}
        ],
    }


@pytest.fixture()
def f34_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    game_store.reset_for_test()
    provider_store.add_connection(
        "text",
        {
            "name": "假文字",
            "baseUrl": "https://fake.llm/v1",
            "apiKey": "sk-fake",
            "model": "fake-model",
        },
    )
    library_store.seed_builtins()
    monkeypatch.setattr(room_mod, "PENDING_CHOICE_TIMEOUT_S", 0.5)
    monkeypatch.setattr(room_mod, "VIEWER_LOST_TIMEOUT_S", 60)
    # 选人替身：测试经 controller 操控行为
    controller: dict = {"choice": "con-1", "queue": [], "calls": [], "fail": False}

    def factory(session, role_id: str):
        async def call(messages, temperature, max_tokens, thinking, tools):
            controller["calls"].append(role_id)
            if controller["fail"]:
                raise RuntimeError("选人服务不可用")
            if controller["queue"]:
                return _tool_msg(controller["queue"].pop(0))
            return _tool_msg(controller["choice"])

        return call

    monkeypatch.setattr(room_mod, "pick_llm_for_role", factory)

    def scripted_llm():
        async def call(messages, temperature, max_tokens, thinking="off"):
            system = messages[0]["content"] if messages else ""
            if "最终裁决" in system:
                return json.dumps({"winner": "pro", "reason": "立论更完整。"}), {"input_tokens": 10}
            if "主持人" in system:
                return "（主持词）感谢各位观众。", {"input_tokens": 10}
            name = "正方一辩" if "正方一辩" in system else "辩手"
            body = "我们主张稳步推进，把效率与风险一起纳入评估，兼顾当下与长远。" * 2
            return f"{name}的观点陈述。{body}", {"input_tokens": 20}

        return call

    monkeypatch.setattr(room_mod, "_default_llm", scripted_llm)
    with TestClient(create_app()) as client:
        yield client, controller
    game_store.reset_for_test()
    reset_config()


def _create_game(client: TestClient, preset_id: str = "debate-4v4-demo") -> str:
    resp = client.post("/api/games", json={"presetId": preset_id})
    assert resp.status_code == 200, resp.text
    return resp.json()["gameId"]


def _free_session(client: TestClient):
    """不走 ws：直接把引擎推进到自由辩论（AI 当值 pro-1）。"""
    game_id = _create_game(client)
    session = room_mod.hub.get_session(game_id)
    engine = session.engine
    engine.start()
    engine.host_complete("开场。")
    engine.submit_speech("正立论。" + "字" * 60)
    engine.submit_speech("反立论。" + "字" * 60)
    engine.host_complete("进入攻辩。")
    for text in ("攻1", "攻2", "攻3", "攻4"):
        engine.submit_speech(text)
    engine.host_complete("进入自由辩论。")
    assert engine.stage().id == "free"
    assert engine.current_actor() == "pro-1"
    return session


def _clear_pipeline(session) -> None:
    """清掉与引擎级推进无关的房间流水线残留（暂存/展示/在途生成）。"""
    if session.generate_task is not None:
        session.generate_task.cancel()
        session.generate_task = None
        session.generate_role = None
    session.staged = None
    session.displaying = None


async def _drive_to_user_pending(session, engine) -> int:
    """推进到自由辩论、用户接管 pro-1 并发言，进入待选；返回提交前的事件序号。"""
    engine.start()
    await room_mod._run_hosting(session, "opening")
    engine.submit_speech("正立论。" + "字" * 60)
    engine.submit_speech("反立论。" + "字" * 60)
    await room_mod._run_hosting(session, "stage_end")
    for text in ("攻1", "攻2", "攻3", "攻4"):
        engine.submit_speech(text)
    await room_mod._run_hosting(session, "stage_end")
    assert engine.stage().id == "free"
    engine.take_over("pro-1")  # 自由辩论首位行动者交给用户
    _clear_pipeline(session)
    seq_before = engine.events[-1].seq
    await room_mod._cmd_submit_speech(session, {"text": USER_TEXT})
    assert engine.pending_pick is True
    assert engine.pending_pick_by == "pro-1"
    return seq_before


def _pending_game(client: TestClient):
    """建一场待开始对局并返回会话与引擎（场景内再推进到待选）。"""
    game_id = _create_game(client)
    session = room_mod.hub.get_session(game_id)
    return session, session.engine


def _events_since(engine, seq: int) -> list:
    return [e for e in engine.events if e.seq > seq]


def _display_from_staged(session) -> None:
    """把当前暂存内容摆成展示状态（提交点前置条件）。"""
    assert session.staged is not None
    session.displaying = {
        "role_id": session.staged["role_id"],
        "text": session.staged["text"],
        "boundary": 0,
        "next_choice": session.staged.get("next_choice"),
    }


# ============================= F-03 =============================


def test_f03_pick_fires_once_with_speech_and_lands(f34_client):
    """候选多于 1 个：生成发言同时恰好一次选人调用；提交后 by=actor、next=所选。"""
    client, controller = f34_client
    session = _free_session(client)
    engine = session.engine
    controller["choice"] = "con-2"

    async def scenario():
        await room_mod.generate_for_actor(session, "pro-1")
        assert controller["calls"] == ["pro-1"]  # 恰好一次，不额外增加等待
        assert session.staged is not None and session.staged["next_choice"] == "con-2"
        seq_before = engine.events[-1].seq
        _display_from_staged(session)
        await room_mod._cmd_display_started(session)
        new_events = _events_since(engine, seq_before)
        assert [e.type for e in new_events][0] == "speech"
        nxt = next(e for e in new_events if e.type == "next_assigned")
        assert nxt.payload["by"] == "actor"
        assert nxt.payload["next"] == "con-2"

    asyncio.run(scenario())


def test_f03_no_pick_when_single_candidate_or_not_free(f34_client):
    """候选只有 1 个、或不是自由辩论阶段：不发选人调用。"""
    client, controller = f34_client
    game_id = _create_game(client)
    session = room_mod.hub.get_session(game_id)
    engine = session.engine
    engine.start()
    engine.host_complete("开场。")

    async def scenario():
        await room_mod.generate_for_actor(session, "pro-1")  # opening：顺序行动
        assert controller["calls"] == []

    asyncio.run(scenario())

    # 自由辩论但候选唯一
    engine.submit_speech("正立论。" + "字" * 60)
    engine.submit_speech("反立论。" + "字" * 60)
    engine.host_complete("进入攻辩。")
    for text in ("攻1", "攻2", "攻3", "攻4"):
        engine.submit_speech(text)
    engine.host_complete("进入自由辩论。")
    assert engine.stage().id == "free"
    session.engine.legal_candidates = lambda: ["con-1"]  # type: ignore[method-assign]

    async def scenario2():
        await room_mod.generate_for_actor(session, "pro-1")
        assert controller["calls"] == []

    asyncio.run(scenario2())


def test_f03_illegal_choice_retry_once_then_legal(f34_client):
    """选人返回非法角色：重试一次，第二次合法则采用。"""
    client, controller = f34_client
    session = _free_session(client)
    controller["queue"] = ["pro-2", "con-3"]  # 第一次非法（同阵营不在候选），第二次合法

    async def scenario():
        await room_mod.generate_for_actor(session, "pro-1")

    asyncio.run(scenario())
    assert controller["calls"] == ["pro-1", "pro-1"]  # 重试一次
    assert session.staged is not None and session.staged["next_choice"] == "con-3"


def test_f03_two_illegal_then_rule_pick(f34_client):
    """两次都非法：放弃选人，提交时按规则代选，比赛继续。"""
    client, controller = f34_client
    session = _free_session(client)
    engine = session.engine
    controller["queue"] = ["pro-2", "pro-3"]

    async def scenario():
        await room_mod.generate_for_actor(session, "pro-1")
        assert session.staged is not None and session.staged["next_choice"] is None
        _display_from_staged(session)
        await room_mod._cmd_display_started(session)
        nxt = [e for e in engine.events if e.type == "next_assigned"][-1]
        assert nxt.payload["by"] == "rule"
        assert engine.current_actor() is not None  # 比赛继续

    asyncio.run(scenario())


def test_f03_pick_failure_does_not_affect_speech(f34_client):
    """选人调用抛异常：发言照常暂存，规则代选。"""
    client, controller = f34_client
    session = _free_session(client)
    engine = session.engine
    controller["fail"] = True

    async def scenario():
        await room_mod.generate_for_actor(session, "pro-1")
        assert session.staged is not None
        assert "观点陈述" in session.staged["text"]
        assert session.staged["next_choice"] is None
        _display_from_staged(session)
        await room_mod._cmd_display_started(session)
        nxt = [e for e in engine.events if e.type == "next_assigned"][-1]
        assert nxt.payload["by"] == "rule"

    asyncio.run(scenario())


def test_f03_speech_followed_immediately_by_next_assigned():
    """事件序：speech 之后紧跟 next_assigned，中间没有其他事件（引擎层）。"""
    engine = standard_engine()  # 已开始并过开场主持，位于 opening 阶段
    engine.submit_speech("正立。" + "字" * 100)
    engine.submit_speech("反立。" + "字" * 100)
    engine.host_complete("进入攻辩。")
    for text in ("攻1", "攻2", "攻3", "攻4"):
        engine.submit_speech(text)
    engine.host_complete("进入自由辩论。")
    events = engine.submit_speech("交锋。" + "字" * 60, next_choice="con-2")
    assert [e.type for e in events] == ["speech", "next_assigned"]
    assert events[1].payload["by"] == "actor"
    assert events[1].payload["next"] == "con-2"


def test_f03_takeover_discards_pick_result(f34_client):
    """暂存发言因接管作废时，选人结果一并丢弃，不影响之后的流转。"""
    client, controller = f34_client
    session = _free_session(client)
    engine = session.engine
    controller["choice"] = "con-2"

    async def scenario():
        await room_mod.generate_for_actor(session, "pro-1")
        assert session.staged is not None and session.staged["next_choice"] == "con-2"
        await room_mod._cmd_takeover(session, "pro-1")  # 接管正在生成的角色
        assert session.staged is None  # 暂存（含选人结果）作废
        # 之后的流转不受影响：交还后 AI 重新生成并正常提交
        await room_mod._cmd_release(session, "pro-1")
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and session.staged is None:
            await asyncio.sleep(0.02)
        assert session.staged is not None and session.staged["role_id"] == "pro-1"
        _display_from_staged(session)
        await room_mod._cmd_display_started(session)
        nxt = [e for e in engine.events if e.type == "next_assigned"][-1]
        assert nxt.payload["by"] in ("actor", "rule")

    asyncio.run(scenario())


# ============================= F-04 =============================


def test_f04_user_speech_enters_pending_with_opponent_candidates(f34_client):
    """用户自由辩论发言后：speech 后没有 next_assigned；候选只含对方有额度者。"""
    client, _controller = f34_client
    session, engine = _pending_game(client)

    async def scenario():
        seq_before = await _drive_to_user_pending(session, engine)
        new_events = _events_since(engine, seq_before)
        assert [e.type for e in new_events] == ["speech"]  # 没有 next_assigned
        snap = room_mod._snapshot_payload(session)
        pending = snap["pendingChoice"]
        assert pending is not None
        assert pending["by"] == "pro-1"
        assert pending["candidates"]
        assert all(cid.startswith("con-") for cid in pending["candidates"])  # 只含对方
        assert 0 < pending["remainingSec"] <= room_mod.PENDING_CHOICE_TIMEOUT_S

    asyncio.run(scenario())


def test_f04_pick_legal_resolves_immediately_and_cancels_timer(f34_client):
    """计时内点选合法角色：立即 next_assigned(by=actor)，下一位开始生成，不再第二条。"""
    client, _controller = f34_client
    session, engine = _pending_game(client)

    async def scenario():
        await _drive_to_user_pending(session, engine)
        seq_before = engine.events[-1].seq
        await room_mod._resolve_pending_choice(session, "con-1")
        new_events = _events_since(engine, seq_before)
        nxt = [e for e in new_events if e.type == "next_assigned"]
        assert len(nxt) == 1 and nxt[0].payload["by"] == "actor"
        assert nxt[0].payload["next"] == "con-1"
        assert engine.pending_pick is False
        # 计时被取消：等过超时点不再产生第二条
        await asyncio.sleep(room_mod.PENDING_CHOICE_TIMEOUT_S + 0.3)
        assert len([e for e in engine.events if e.type == "next_assigned"]) == len(nxt)
        # 下一位（con-1，AI）开始生成
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and session.staged is None:
            await asyncio.sleep(0.02)
        assert session.staged is not None and session.staged["role_id"] == "con-1"

    asyncio.run(scenario())


def test_f04_pending_timeout_rule_pick(f34_client):
    """计时到期未选：恰好一条 next_assigned（by=rule）。"""
    client, _controller = f34_client
    session, engine = _pending_game(client)

    async def scenario():
        await _drive_to_user_pending(session, engine)
        seq_before = engine.events[-1].seq
        await asyncio.sleep(room_mod.PENDING_CHOICE_TIMEOUT_S + 0.4)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and engine.pending_pick:
            await asyncio.sleep(0.02)
        new_events = _events_since(engine, seq_before)
        nxt = [e for e in new_events if e.type == "next_assigned"]
        assert len(nxt) == 1 and nxt[0].payload["by"] == "rule"

    asyncio.run(scenario())


def test_f04_pick_illegal_error_and_still_pending(f34_client):
    """点选非法角色：返回错误，事件流不变，仍在待选。"""
    client, _controller = f34_client
    game_id = _create_game(client)
    session = room_mod.hub.get_session(game_id)
    engine = session.engine
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()  # snapshot
        asyncio.run(_drive_to_user_pending(session, engine))
        seq_before = engine.events[-1].seq
        ws.send_text(json.dumps({"type": "pick_next", "roleId": "pro-2"}))  # 同阵营，非法
        got_error = None
        for _ in range(40):  # 之前驱动期间广播的消息先排队，错误在其后
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "error":
                got_error = msg
                break
        assert got_error is not None and "不能指定" in got_error["detail"]
        assert engine.pending_pick is True
        assert _events_since(engine, seq_before) == []  # 事件流不变


def test_f04_candidates_switch_to_own_faction_when_opponents_empty(f34_client):
    """对方全部没有额度时，候选切到本方（含自己）。"""
    client, _controller = f34_client
    session, engine = _pending_game(client)

    async def scenario():
        await _drive_to_user_pending(session, engine)
        engine.quota["team:con"] = 0.0
        snap = room_mod._snapshot_payload(session)
        candidates = snap["pendingChoice"]["candidates"]
        assert candidates
        assert all(cid.startswith("pro-") for cid in candidates)
        assert "pro-1" in candidates  # 含自己

    asyncio.run(scenario())


def test_f04_pause_suspends_timer_and_resume_keeps_remaining(f34_client):
    """待选期间暂停：不代选；继续后剩余时间保留，到期再代选。"""
    client, _controller = f34_client
    session, engine = _pending_game(client)

    async def scenario():
        await _drive_to_user_pending(session, engine)
        remaining_before = room_mod.pending_remaining_sec(session)
        event = engine.pause("user")
        room_mod._suspend_pending_timer(session)
        await asyncio.sleep(room_mod.PENDING_CHOICE_TIMEOUT_S + 0.3)  # 超过时限
        assert engine.pending_pick is True  # 暂停期间不代选
        assert not any(e.seq > event.seq and e.type == "next_assigned" for e in engine.events)
        await room_mod.resume_game_session(session)
        assert engine.pending_pick is True  # 继续后仍在待选
        remaining_after = room_mod.pending_remaining_sec(session)
        assert remaining_after <= remaining_before  # 剩余时间保留
        await asyncio.sleep(remaining_after + 0.4)
        assert engine.pending_pick is False
        assert any(e.type == "next_assigned" and e.payload["by"] == "rule" for e in engine.events)

    asyncio.run(scenario())


def test_f04_release_resolves_by_rule(f34_client):
    """待选期间交还该角色：立即规则代选。"""
    client, _controller = f34_client
    session, engine = _pending_game(client)

    async def scenario():
        await _drive_to_user_pending(session, engine)
        await room_mod._cmd_release(session, "pro-1")  # 交还上一位发言者
        assert engine.pending_pick is False
        assert engine.events[-1].type == "next_assigned"
        assert engine.events[-1].payload["by"] == "rule"

    asyncio.run(scenario())


def test_f04_takeover_other_role_resolves_by_rule(f34_client):
    """待选期间接管别的角色：立即规则代选。"""
    client, _controller = f34_client
    session, engine = _pending_game(client)

    async def scenario():
        await _drive_to_user_pending(session, engine)
        await room_mod._cmd_takeover(session, "con-1")  # 接管别的角色
        assert engine.pending_pick is False
        assert engine.events[-1].payload["by"] == "rule"

    asyncio.run(scenario())


def test_f04_restore_from_snapshot_resolves_by_rule(f34_client):
    """重启恢复到待选状态：立即规则代选，不让对局卡住。"""
    client, _controller = f34_client
    session, engine = _pending_game(client)

    async def scenario():
        await _drive_to_user_pending(session, engine)

    asyncio.run(scenario())
    session.persist()
    room_mod.hub.sessions.pop(session.game_id)
    restored = room_mod.hub.get_session(session.game_id)
    assert restored.engine.pending_pick is False
    rule_picks = [
        e for e in restored.engine.events if e.type == "next_assigned" and e.payload["by"] == "rule"
    ]
    assert rule_picks
    restored.persist()


def test_f04_stage_completion_skips_pending(f34_client):
    """这句发言让阶段完成：不进入待选，直接进入等待主持。"""
    client, _controller = f34_client
    session, engine = _pending_game(client)

    async def scenario():
        await _drive_to_user_pending(session, engine)
        await room_mod._cmd_release(session, "pro-1")  # 规则代选，行动权落到某 AI 角色
        actor = engine.current_actor()
        assert engine.pending_pick is False and actor is not None
        await room_mod._cmd_takeover(session, actor)  # 用户接管当前行动者
        # 双方额度都压到最小有效字数以下：这句提交即跳过并完成阶段
        engine.quota["team:pro"] = 1.0
        engine.quota["team:con"] = 1.0
        seq_before = engine.events[-1].seq
        await room_mod._cmd_submit_speech(session, {"text": "收尾发言。"})
        # 全程没有任何 next_assigned（未进入待选），直接走主持过渡进下一阶段
        new_types = [e.type for e in _events_since(engine, seq_before)]
        assert "next_assigned" not in new_types
        assert new_types[0] == "speech_skipped"
        assert "host_message" in new_types and "stage_entered" in new_types

    asyncio.run(scenario())
    assert engine.pending_pick is False


def test_f04_pending_fields_persisted_and_cleared(f34_client):
    """待选状态随引擎快照持久化；不在待选（对局结束）时字段为空。"""
    client, _controller = f34_client
    session, engine = _pending_game(client)

    async def scenario():
        await _drive_to_user_pending(session, engine)

    asyncio.run(scenario())
    snap = room_mod._snapshot_payload(session)
    assert snap["pendingChoice"] is not None
    session.persist()
    saved = json.loads(game_store.load_game(session.game_id)["snapshot_json"])
    assert saved["pending_pick"] is True
    assert saved["pending_pick_by"] == "pro-1"
    engine.end("user_request")
    assert room_mod._snapshot_payload(session)["pendingChoice"] is None


# ============================= F-08 =============================


def test_f08_reminder_once_per_role_per_pool():
    """角色余额首次降到 30 秒以内：恰好一条提醒；之后再轮到它不再产生。"""
    engine = standard_engine()  # 已开始并过开场主持，位于 opening 阶段
    engine.submit_speech("正立。" + "字" * 100)
    engine.submit_speech("反立。" + "字" * 100)
    engine.host_complete("进入攻辩。")
    for text in ("攻1", "攻2", "攻3", "攻4"):
        engine.submit_speech(text)
    engine.host_complete("进入自由辩论。")
    # 交替发言直到某角色的额度池首次跌破 30 秒：提醒恰好一条（交锋系数递减，句数不定）
    reminders: list = []
    speaker_id = ""
    for _ in range(30):
        if engine.waiting_hosting:
            break
        events = engine.submit_speech("字" * 190)
        reminders = [e for e in events if e.type == "quota_reminder"]
        if reminders:
            speaker_id = reminders[0].payload["role"]
            break
        reminders = []
    assert len(reminders) == 1
    # 之后再轮到它（同一额度池）：不再产生新提醒
    for _ in range(6):
        if engine.waiting_hosting:
            break
        engine.submit_speech("字" * 5)
    same = [
        e for e in engine.events if e.type == "quota_reminder" and e.payload["role"] == speaker_id
    ]
    assert len(same) == 1


def test_f08_low_quota_prompt_injected_not_in_memory(f34_client):
    """下一次生成请求的提示含收尾提醒和正确的剩余秒数；角色记忆里不含提醒。"""
    client, _controller = f34_client
    session = _free_session(client)
    engine = session.engine
    engine.quota["team:pro"] = 17.5  # pro-1 余额 ≤ 30 且 > 0
    brief = room_mod.build_brief(session, "pro-1")
    assert brief.quota_left_sec == pytest.approx(17.5)
    prompt = speaker.build_system_prompt(brief, engine.rules.game.name)
    assert "收尾" in prompt
    assert "18 秒" in prompt  # {17.5:.0f} → "18"
    # 余额充足的角色没有提醒
    engine.quota["team:con"] = 40.0
    brief_con = room_mod.build_brief(session, "con-1")
    prompt_con = speaker.build_system_prompt(brief_con, engine.rules.game.name)
    assert "收尾" not in prompt_con

    async def scenario():
        await room_mod.generate_for_actor(session, "pro-1")

    asyncio.run(scenario())
    mem_text = "\n".join(m.content for m in session.memory.memory_of("pro-1").messages)
    assert "收尾" not in mem_text  # 提醒不写入角色记忆


def test_f08_new_stage_pool_recounts():
    """阶段切换后，新阶段的额度池重新计算一次提醒（按角色+池去重）。"""
    engine = GameEngine(standard_rules())
    engine.rules.speech_defaults.low_quota_remind_sec = 90
    engine.start()
    engine.host_complete("开场。")
    # 470 字 @240 ≈ 117.5s → pro-1 池 180-117.5=62.5 ≤ 90：开篇池提醒一次
    events = engine.submit_speech("字" * 470)
    assert [e.payload["role"] for e in events if e.type == "quota_reminder"] == ["pro-1"]
    # 反方立论 25s：不提醒
    events = engine.submit_speech("反立。" + "字" * 100)
    assert [e for e in events if e.type == "quota_reminder"] == []
    engine.host_complete("进入攻辩。")
    # 进入攻辩：pro-2 新池 60 ≤ 90 → 新阶段重新计算，提醒一次
    entered = [e for e in engine.events if e.type == "quota_reminder"]
    assert [e.payload["role"] for e in entered] == ["pro-1", "pro-2"]
    pro2 = [e for e in engine.events if e.type == "quota_reminder" and e.payload["role"] == "pro-2"]
    assert len(pro2) == 1


def test_f08_full_match_reminder_bounded(f34_client):
    """整场假对局：quota_reminder 条数不超过角色数 × 阶段数。"""
    client, _controller = f34_client
    game_id = _create_game(client)
    session = room_mod.hub.get_session(game_id)
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        got_pending = None
        for _ in range(800):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "conductor_event" and msg.get("kind") == "pending":
                got_pending = msg["pending"]
                break
            if msg.get("type") == "display_command":
                ws.send_text(json.dumps({"type": "display_started"}))
                ws.send_text(json.dumps({"type": "display_ended"}))
        assert got_pending is not None
    reminders = [e for e in session.engine.events if e.type == "quota_reminder"]
    assert len(reminders) <= len(session.engine.rules.roles) * len(session.engine.rules.stages)
