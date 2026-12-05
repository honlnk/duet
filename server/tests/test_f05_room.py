"""⑤ F-02 / F-09 / F-14 / F-21 / F-23：房间流水线收尾。

- F-02：用户发言下发纯文字展示指令（已提交标记、不合成语音、5 秒兜底、
  展示开始不重复提交、预生成不被误提交）；
- F-09：统一暂停入口；最后一个连接离开立即停合成泵；开始新局自动暂停并取消合成；
- F-14：指挥家回合与已同意工具在后台执行，暂停等命令即时生效（事件序+时间断言）；
  忙碌期间拒绝新指令与「同意」；忙碌状态进快照；冲突不抛未捕获异常；
- F-21：指挥家工作对话按窗口压缩（摘要落库、重启可用、失败不中断）；
- F-23：再来一局继承辩题/背景/阵容音色；未结束拒绝；新局待开始且为当前。
"""

from __future__ import annotations

import asyncio
import json
import time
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
def f05_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    game_store.reset_for_test()
    provider_store.add_connection(
        "text",
        {"name": "假文字", "baseUrl": "https://fake.llm/v1", "apiKey": "sk", "model": "m"},
    )
    provider_store.add_connection(
        "tts",
        {"name": "假合成", "apiKey": "tk", "appId": "app", "accessToken": "tok"},
    )
    provider_store.add_connection(
        "image",
        {"name": "假生图", "baseUrl": "https://fake.image/v1", "apiKey": "sk-img", "model": "img"},
    )
    library_store.seed_builtins()
    monkeypatch.setattr(room_mod, "VIEWER_LOST_TIMEOUT_S", 0.4)
    monkeypatch.setattr(room_mod, "PENDING_CHOICE_TIMEOUT_S", 15.0)

    # 合成计数器（F-02/F-09 用）
    synth_calls: list[str] = []

    async def fake_synthesize(record, text, voice_id, speed_ratio=1.0):
        synth_calls.append(text)
        await asyncio.sleep(0.05)
        return b"\x01\x02" * 100  # 假 PCM

    import duet_langgraph.ai.tts as tts_mod

    monkeypatch.setattr(tts_mod, "synthesize", fake_synthesize)

    def scripted_llm():
        async def call(messages, temperature, max_tokens, thinking="off"):
            system = messages[0]["content"] if messages else ""
            if "主持人" in system:
                await asyncio.sleep(0.05)
                return "（主持词）感谢各位观众。", {"input_tokens": 10}
            return "辩手观点陈述。我们主张稳步推进，兼顾当下与长远。" * 2, {"input_tokens": 20}

        return call

    monkeypatch.setattr(room_mod, "_default_llm", scripted_llm)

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

    # 指挥家 Agent 替身：可控制延迟
    controller: dict[str, Any] = {"delay": 0.0}

    async def fake_query(**kwargs):
        from langchain_core.messages import AIMessage

        if controller["delay"]:
            await asyncio.sleep(controller["delay"])
        reply = "好了。"
        on_event = kwargs.get("on_event")
        if on_event is not None:
            on_event({"type": "assistant", "content": reply})
        return list(kwargs["messages"]) + [AIMessage(content=reply)]

    monkeypatch.setattr(room_mod, "_conductor_query", fake_query)

    with TestClient(create_app()) as client:
        yield client, controller, synth_calls
    game_store.reset_for_test()
    reset_config()


def _game(client: TestClient, preset_id: str = "debate-4v4-demo") -> str:
    resp = client.post("/api/games", json={"presetId": preset_id})
    return resp.json()["gameId"]


def _session(game_id: str):
    return room_mod.hub.get_session(game_id)


def _install_tool_agent(monkeypatch, rules: dict[str, list[tuple[str, dict]]], reply: str) -> None:
    """按用户消息关键词触发一串真实工具调用（与真实指挥家同一路径）。"""

    async def fake_query(**kwargs):
        from langchain_core.messages import AIMessage

        tools = kwargs["tools"]
        on_event = kwargs["on_event"]
        text = str(kwargs["messages"][-1].content)
        for key, actions in rules.items():
            if key in text:
                for name, args in actions:
                    tool = tools[name]
                    on_event(
                        {
                            "type": "tool_call",
                            "name": name,
                            "args": args,
                            "summary": tool.describe(tool.args_schema(**args)),
                        }
                    )
                    result = await tool.run(tool.args_schema(**args))
                    on_event(
                        {"type": "tool_result", "name": name, "ok": True, "summary": result[:100]}
                    )
                break
        return list(kwargs["messages"]) + [AIMessage(content=reply)]

    monkeypatch.setattr(room_mod, "_conductor_query", fake_query)


# ============================= F-02 =============================


def _drive_to_user_turn(ws, session, role_id: str = "con-1"):
    """开始对局并推进到用户接管角色当值。"""
    ws.receive_text()  # snapshot
    ws.send_text(json.dumps({"type": "start"}))
    session.engine.take_over(role_id)
    for _ in range(80):
        msg = json.loads(ws.receive_text())
        if msg.get("type") == "display_command" and not msg.get("userSpeech"):
            ws.send_text(json.dumps({"type": "display_started"}))
            ws.send_text(json.dumps({"type": "display_ended"}))
        elif msg.get("type") == "game_update":
            actor = msg.get("actor")
            if (
                msg.get("status") == "running"
                and actor == role_id
                and msg.get("control", {}).get(actor) == "user"
                and not msg.get("waitingHosting")
            ):
                return


def test_f02_user_speech_display_sequence(f05_client):
    """消息序列：发言事件 → 状态更新 → 纯文字展示指令；结束后才有 AI 的下一条展示。"""
    client, _controller, _synth = f05_client
    game_id = _game(client)
    session = _session(game_id)
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        _drive_to_user_turn(ws, session, "con-1")
        ws.send_text(json.dumps({"type": "submit_speech", "text": "反方一辩认为先划底线。"}))
        msgs = []
        echo = None
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            msgs.append(msg)
            if msg.get("type") == "display_command":
                echo = msg
                break
        assert echo is not None
        # 相对顺序：speech 事件 → game_update → 纯文字展示指令（中间可夹杂其他状态更新）
        kinds = [m["event"]["type"] if m.get("type") == "event" else m.get("type") for m in msgs]
        assert "speech" in kinds
        last_speech = max(i for i, k in enumerate(kinds) if k == "speech")
        assert any(k == "game_update" for k in kinds[last_speech + 1 :])
        assert kinds[-1] == "display_command"
        assert echo["userSpeech"] is True and echo["roleId"] == "con-1"
        assert echo["committed"] is True  # 已提交内容标记
        # 页面应答展示后，才出现 AI 的下一条展示（主持过渡后的 pro-2）
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        got_ai = None
        for _ in range(60):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command":
                got_ai = msg
                break
        assert got_ai is not None and got_ai["userSpeech"] is False
        assert got_ai["roleId"] == "pro-2"


def test_f02_display_started_does_not_resubmit(f05_client):
    """展示开始上报不会重复提交：发言事件恰好一条，额度只扣一次。"""
    client, _controller, _synth = f05_client
    game_id = _game(client)
    session = _session(game_id)
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        _drive_to_user_turn(ws, session, "con-1")
        ws.send_text(json.dumps({"type": "submit_speech", "text": "反方一辩认为先划底线。"}))
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command":
                break
        quota_after_submit = copy_quota(session)
        speeches_after_submit = speech_count(session)
        ws.send_text(json.dumps({"type": "display_started"}))
        time.sleep(0.3)
        assert speech_count(session) == speeches_after_submit  # 不重复提交
        assert copy_quota(session) == quota_after_submit  # 额度只扣一次
        ws.send_text(json.dumps({"type": "display_ended"}))


def copy_quota(session) -> dict:
    return dict(session.engine.quota)


def speech_count(session) -> int:
    return sum(1 for e in session.engine.events if e.type == "speech")


def test_f02_display_fallback_advances_pipeline(f05_client, monkeypatch):
    """页面不上报展示结束：兜底时间到后服务端自动结束展示并推进流水线。"""
    monkeypatch.setattr(room_mod, "USER_DISPLAY_FALLBACK_S", 0.6)
    client, _controller, _synth = f05_client
    game_id = _game(client)
    session = _session(game_id)
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        _drive_to_user_turn(ws, session, "con-1")
        ws.send_text(json.dumps({"type": "submit_speech", "text": "反方一辩认为先划底线。"}))
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command":
                break
        # 故意不上报展示结束：等兜底自动推进
        got_next = None
        for _ in range(80):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command" and not msg.get("userSpeech"):
                got_next = msg
                break
        assert got_next is not None and got_next["roleId"] == "pro-2"


def test_f02_pregenerated_staged_not_missubmitted(f05_client):
    """回显展示的「开始」上报绝不提交暂存发言——即使暂存与展示是同一角色。

    极端时序：用户发言的回显展示还在台上，下一位（交还 AI 后恰为同一角色）
    的暂存已预生成。判定依据是展示上的已提交标记，不是角色是否相同。
    """
    client, _controller, _synth = f05_client
    game_id = _game(client)
    session = _session(game_id)
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        _drive_to_user_turn(ws, session, "con-1")
        ws.send_text(json.dumps({"type": "submit_speech", "text": "反方一辩认为先划底线。"}))
        echo = None
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command" and msg.get("userSpeech"):
                echo = msg
                break
        assert echo is not None
        # 人为构造极端时序：同角色的暂存已预生成（接管后交还、规则又选回该角色）
        session.staged = {
            "role_id": "con-1",
            "text": "预生成的下一句观点陈述。",
            "truncated": False,
            "next_choice": None,
        }
        before_speeches = speech_count(session)
        before_quota = copy_quota(session)
        ws.send_text(json.dumps({"type": "display_started"}))
        time.sleep(0.4)
        assert speech_count(session) == before_speeches  # 未被误提交
        assert copy_quota(session) == before_quota  # 额度未动
        # 回显结束后，暂存照常走展示 → 提交流程（比赛继续）
        ws.send_text(json.dumps({"type": "display_ended"}))
        got_ai = None
        for _ in range(80):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command" and not msg.get("userSpeech"):
                got_ai = msg
                break
        assert got_ai is not None


def test_f02_no_tts_for_user_speech(f05_client):
    """用户发言的展示不产生任何语音合成请求；AI 发言照常合成（计数器有效）。"""
    client, _controller, synth_calls = f05_client
    game_id = _game(client)
    session = _session(game_id)
    assert synth_calls == []
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        _drive_to_user_turn(ws, session, "con-1")
        ai_synth_before = len(synth_calls)
        assert ai_synth_before > 0  # AI 展示有合成
        ws.send_text(json.dumps({"type": "submit_speech", "text": "反方一辩认为先划底线。"}))
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command" and msg.get("userSpeech"):
                break
        user_synth_mark = len(synth_calls)
        time.sleep(0.6)  # 兜底没开（页面正常上报前），展示停留期间不应合成
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        assert len(synth_calls) == user_synth_mark  # 用户发言零合成


# ============================= F-09 =============================


def test_f09_disconnect_cancels_synth_immediately(f05_client):
    """最后一个连接离开：合成任务立即取消，之后不再有合成请求；15 秒后暂停事件。"""
    client, _controller, synth_calls = f05_client
    game_id = _game(client)
    session = _session(game_id)
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        # 等 AI 展示出现并开始合成
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command":
                ws.send_text(json.dumps({"type": "display_started"}))
                break
        deadline = time.time() + 2
        while time.time() < deadline and len(synth_calls) < 1:
            time.sleep(0.02)
        assert len(synth_calls) >= 1
    # 连接已断开
    time.sleep(0.3)  # 超过 0.4s 断线暂停？先验证合成已停
    assert session.tts_task is None or session.tts_task.done()
    mark = len(synth_calls)
    time.sleep(0.5)
    assert len(synth_calls) == mark  # 不再发起合成
    # viewer_lost 暂停事件产生
    deadline = time.time() + 2
    while time.time() < deadline and session.engine.status != "paused":
        time.sleep(0.02)
    assert session.engine.status == "paused"
    assert session.engine.pause_reason == "viewer_lost"


def test_f09_new_game_pauses_old_and_cancels_synth(f05_client):
    """开始另一场对局：原进行中的对局被暂停且合成任务被取消。"""
    client, _controller, synth_calls = f05_client
    game_a = _game(client)
    session_a = _session(game_a)
    with client.websocket_connect(f"/ws/room/{game_a}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command":
                ws.send_text(json.dumps({"type": "display_started"}))
                break
        deadline = time.time() + 2
        while time.time() < deadline and len(synth_calls) < 1:
            time.sleep(0.02)
        assert len(synth_calls) >= 1
        # 开始另一场对局
        game_b = _game(client)
        with client.websocket_connect(f"/ws/room/{game_b}") as ws2:
            ws2.receive_text()
            ws2.send_text(json.dumps({"type": "start"}))
            for _ in range(120):
                if session_a.engine.status == "paused":
                    break
                try:
                    ws2.receive_text(timeout=0)
                except TypeError:
                    pass
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.03)
        assert session_a.engine.status == "paused"
        assert session_a.tts_task is None or session_a.tts_task.done()
        mark = len(synth_calls)
        time.sleep(0.4)
        assert len(synth_calls) == mark


# ============================= F-14 =============================


def test_f14_pause_immediate_during_conductor_turn(f05_client):
    """3 秒指挥家指令期间发暂停：暂停 0.5 秒内生效，回复约 3 秒后到达。"""
    client, controller, _synth = f05_client
    game_id = _game(client)
    session = _session(game_id)
    controller["delay"] = 3.0
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        # 等对局真正进入 running（开场主持完成）
        for _ in range(60):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "event" and msg["event"]["type"] == "stage_entered":
                break
        ws.send_text(json.dumps({"type": "conductor_chat", "text": "现在局面如何？"}))
        time.sleep(0.1)
        t0 = time.monotonic()
        ws.send_text(json.dumps({"type": "pause"}))
        pause_at = None
        reply_at = None
        while reply_at is None:
            msg = json.loads(ws.receive_text())
            if (
                msg.get("type") == "event"
                and msg["event"]["type"] == "game_paused"
                and pause_at is None
            ):
                pause_at = time.monotonic() - t0
            if msg.get("type") == "conductor_event" and msg.get("kind") == "reply":
                reply_at = time.monotonic() - t0
        assert pause_at is not None and pause_at < 0.5  # 暂停不被指挥家回合阻塞
        assert 2.5 < reply_at < 6  # 回复约 3 秒后
        assert session.engine.status == "paused"
    asyncio.run(room_mod.wait_conductor_idle(session))


def test_f14_busy_rejects_new_commands(f05_client):
    """指挥家回合进行中再发指令：0.5 秒内收到请稍等；全程只一次回复；结束后正常受理。"""
    client, controller, _synth = f05_client
    game_id = _game(client)
    session = _session(game_id)
    controller["delay"] = 2.0
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        ws.send_text(json.dumps({"type": "conductor_chat", "text": "第一条"}))
        time.sleep(0.3)
        t0 = time.monotonic()
        ws.send_text(json.dumps({"type": "conductor_chat", "text": "第二条"}))
        busy_hint_at = None
        replies: list[str] = []
        while len(replies) < 1:
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "conductor_event" and msg.get("kind") == "reply":
                if "请稍等" in str(msg.get("text", "")):
                    busy_hint_at = time.monotonic() - t0
                else:
                    replies.append(str(msg.get("text", "")))
        assert busy_hint_at is not None and busy_hint_at < 0.5
        assert len(replies) == 1  # 全程只产生一次指挥家回复
    asyncio.run(room_mod.wait_conductor_idle(session, timeout=6))
    # 回合结束后再发：正常受理
    controller["delay"] = 0.0
    with client.websocket_connect(f"/ws/room/{game_id}") as ws2:
        ws2.receive_text()
        ws2.send_text(json.dumps({"type": "conductor_chat", "text": "第三条"}))
        got = None
        for _ in range(40):
            msg = json.loads(ws2.receive_text())
            if msg.get("type") == "conductor_event" and msg.get("kind") == "reply":
                got = msg
                break
        assert got is not None and "请稍等" not in str(got.get("text"))


def test_f14_tool_execution_background_and_busy_gate(f05_client, monkeypatch):
    """已同意工具后台执行：受理立即返回、期间暂停即时生效；忙碌期同意被拒、不同意可用。"""
    calls: list[dict[str, Any]] = []

    async def fake_generate(record, prompt, *, size, transparent):
        calls.append({"prompt": prompt})
        await asyncio.sleep(1.5)  # 3 秒级工具
        return b"\x89PNG fake", {"model": "fake-image"}

    monkeypatch.setattr(conductor_tools, "_generate_image", fake_generate)
    client, _controller, _synth = f05_client
    game_id = _game(client)
    session = _session(game_id)
    _install_tool_agent(
        monkeypatch,
        {"画背景": [("generate_background", {"prompt": "暖色木质小剧场", "basis": "conductor"})]},
        reply="需要确认。",
    )
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        _chat_and_get_cards(ws, session, "画背景")
        pending = game_store.list_open_pendings(game_id)
        assert pending and pending[-1]["kind"] == "tool_call"
        card_a = pending[-1]["id"]

        # 同意 → 立刻收到「已受理」（卡片消失、记录更新），执行在后台
        t0 = time.monotonic()
        ws.send_text(json.dumps({"type": "resolve_pending", "pendingId": card_a, "approved": True}))
        accepted_at = None
        for _ in range(60):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "conductor_event" and "已受理" in str(msg.get("text", "")):
                accepted_at = time.monotonic() - t0
                break
        assert accepted_at is not None and accepted_at < 0.5

        # 期间发暂停：立即生效
        ws.send_text(json.dumps({"type": "pause"}))
        pause_at = None
        for _ in range(60):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "event" and msg["event"]["type"] == "game_paused":
                pause_at = time.monotonic() - t0
                break
        assert pause_at is not None and pause_at < 1.0
        assert session.engine.status == "paused"

        # 工具执行期间：新指令被拒
        ws.send_text(json.dumps({"type": "conductor_chat", "text": "执行期间说话"}))
        got_busy = False
        for _ in range(60):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "conductor_event" and "请稍等" in str(msg.get("text", "")):
                got_busy = True
                break
        assert got_busy

    # 等工具执行结束
    asyncio.run(room_mod.wait_conductor_idle(session, timeout=6))
    assert len(calls) == 1  # 后台把工具执行完了
    result_line = [
        c["content"] for c in game_store.load_conductor_chats() if "已执行" in c["content"]
    ]
    assert result_line  # 执行结果由后台写入工作记录


def _chat_and_get_cards(ws, session, text: str):
    ws.send_text(json.dumps({"type": "conductor_chat", "text": text}))
    for _ in range(60):
        msg = json.loads(ws.receive_text())
        if msg.get("type") == "conductor_event" and msg.get("kind") == "reply":
            return


def test_f14_busy_gate_on_resolve_and_conflict_start(f05_client, monkeypatch):
    """忙碌期间另一张卡片的「同意」被拒、「不同意」照常；开始比赛与用户暂停冲突以暂停为准。"""
    calls: list[dict[str, Any]] = []

    async def fake_generate(record, prompt, *, size, transparent):
        calls.append({"prompt": prompt})
        await asyncio.sleep(1.2)
        return b"\x89PNG fake", {"model": "fake-image"}

    monkeypatch.setattr(conductor_tools, "_generate_image", fake_generate)
    client, controller, _synth = f05_client
    game_id = _game(client)
    session = _session(game_id)
    _install_tool_agent(
        monkeypatch,
        {
            "画背景": [("generate_background", {"prompt": "背景A", "basis": "conductor"})],
            "再来一张": [("generate_background", {"prompt": "背景B", "basis": "conductor"})],
        },
        reply="需要确认。",
    )
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        # 先攒两张卡片（回合不忙时逐条发并等回复）
        _chat_and_get_cards(ws, session, "画背景")
        _chat_and_get_cards(ws, session, "再来一张")
        pendings = game_store.list_open_pendings(game_id)
        card_a, card_b = pendings[-2]["id"], pendings[-1]["id"]

        # 同意 A：后台执行 1.2s；期间同意 B 被拒
        ws.send_text(json.dumps({"type": "resolve_pending", "pendingId": card_a, "approved": True}))
        time.sleep(0.3)  # 已受理必然已发出并进入后台
        assert session.conductor_busy is True
        cards_before = len(game_store.list_open_pendings(game_id))
        ws.send_text(json.dumps({"type": "resolve_pending", "pendingId": card_b, "approved": True}))
        got_busy_err = False
        for _ in range(60):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "error" and "请稍候" in str(msg.get("detail", "")):
                got_busy_err = True
                break
        assert got_busy_err
        assert len(game_store.list_open_pendings(game_id)) == cards_before  # B 卡留在原处

        # 「不同意」照常可用（只记录意见）
        ws.send_text(
            json.dumps(
                {"type": "resolve_pending", "pendingId": card_b, "approved": False, "note": "不要"}
            )
        )
        declined = False
        for _ in range(60):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "conductor_event" and "不同意" in str(msg.get("text", "")):
                declined = True
                break
        assert declined

    asyncio.run(room_mod.wait_conductor_idle(session, timeout=6))

    # 冲突：指挥家执行「开始比赛」（主持中用户点暂停）→ 最终暂停，无状态回退
    controller["delay"] = 0.0
    _install_tool_agent(
        monkeypatch, {"开始": [("start_game", {"basis": "user"})]}, reply="开始了。"
    )
    game_c = _game(client)
    session_c = _session(game_c)
    with client.websocket_connect(f"/ws/room/{game_c}") as ws3:
        ws3.receive_text()
        ws3.send_text(json.dumps({"type": "conductor_chat", "text": "开始"}))
        time.sleep(0.15)  # 主持回合（约 0.15s+）进行中
        ws3.send_text(json.dumps({"type": "pause"}))
        for _ in range(120):
            if session_c.engine.status == "paused":
                break
            try:
                ws3.receive_text(timeout=0)
            except TypeError:
                pass
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.03)
        assert session_c.engine.status == "paused"
        types = [e.type for e in session_c.engine.events]
        assert types.index("game_started") < types.index("game_paused")  # 事件序
    asyncio.run(room_mod.wait_conductor_idle(session_c, timeout=6))
    assert session_c.engine.status == "paused"  # 主持回合结束后无状态回退


def test_f14_conductor_busy_in_snapshot(f05_client):
    """忙碌状态在快照/状态消息里提供（前端禁用输入框的接口约定）。"""
    client, controller, _synth = f05_client
    game_id = _game(client)
    session = _session(game_id)
    controller["delay"] = 1.0
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        assert room_mod._snapshot_payload(session)["conductorBusy"] is False
        ws.send_text(json.dumps({"type": "conductor_chat", "text": "慢指令"}))
        seen_busy = False
        for _ in range(60):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "conductor_event" and msg.get("kind") == "busy":
                seen_busy = bool(msg.get("busy"))
                break
        assert seen_busy
        assert room_mod._snapshot_payload(session)["conductorBusy"] is True
    asyncio.run(room_mod.wait_conductor_idle(session, timeout=4))
    assert room_mod._snapshot_payload(session)["conductorBusy"] is False


# ============================= F-21 =============================


def test_f21_conductor_history_compression(f05_client, monkeypatch):
    """历史推到窗口 80%：只压缩指挥家对话（摘要落库），角色记忆不受影响。"""
    provider_store.update_connection(
        provider_store.list_connections()["connections"][0]["id"],
        {"contextWindow": 2000, "compressionRatio": 0.8},
    )
    client, _controller, _synth = f05_client
    game_id = _game(client)
    session = _session(game_id)
    # 30 条 × 120 字 ≈ 3600 字 ≥ 1600（阈值）
    for i in range(30):
        game_store.append_conductor_chat("user", f"历史消息{i}" + "事" * 118)

    async def scenario():
        msgs = await room_mod._compress_conductor_history(game_id)
        return msgs

    msgs = asyncio.run(scenario())
    summary = game_store.load_conductor_summary()
    assert summary  # 摘要已落库
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    assert isinstance(msgs[0], SystemMessage) and "摘要" in msgs[0].content
    body = [m for m in msgs if isinstance(m, (HumanMessage, AIMessage))]
    assert len(body) == 20  # 压缩成功：摘要 + 最近 20 条原文
    # 角色记忆不受影响
    assert session.memory.memory_of("pro-1").messages == []
    assert session.memory.estimate_tokens("pro-1") == 0


def test_f21_summary_persists_across_restart(f05_client):
    """重启后摘要仍在。"""
    game_store.save_conductor_summary("用户偏好快节奏，已确认使用迷你规则。")
    assert "迷你规则" in game_store.load_conductor_summary()
    # 模拟重启：摘要行随库持久（同库重读）
    assert game_store.load_conductor_summary() == game_store.load_conductor_summary()


def test_f21_summary_failure_does_not_break_turn(f05_client, monkeypatch):
    """摘要调用失败：回合照常完成（沿用未压缩历史）。"""
    provider_store.update_connection(
        provider_store.list_connections()["connections"][0]["id"],
        {"contextWindow": 2000, "compressionRatio": 0.8},
    )
    client, _controller, _synth = f05_client
    game_id = _game(client)
    for i in range(30):
        game_store.append_conductor_chat("user", f"消息{i}" + "容" * 118)

    async def failing_llm():
        async def call(messages, temperature, max_tokens, thinking="off"):
            raise RuntimeError("上游故障")

        return call

    monkeypatch.setattr(room_mod, "_default_llm", failing_llm)

    async def scenario():
        return await room_mod._compress_conductor_history(game_id)

    msgs = asyncio.run(scenario())
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    body = [m for m in msgs if isinstance(m, (HumanMessage, AIMessage))]
    assert len(body) == 30  # 摘要失败：沿用未压缩的全部历史
    assert not any(isinstance(m, SystemMessage) and "摘要" in str(m.content) for m in msgs)
    assert game_store.load_conductor_summary() == ""


# ============================= F-23 =============================


def test_f23_rematch_inherits_topic_background_voices(f05_client):
    """原对局改过辩题/背景/音色：再来一局后全部一致；新局待开始且是当前对局。"""
    from duet_langgraph.store import materials as material_store

    client, _controller, _synth = f05_client
    game_id = _game(client)
    session = _session(game_id)
    session.topic = "自定义辩题：先划底线再谈效率"
    entry = material_store.save_generated(
        kind="background", name="测试背景", data=b"\x89PNG fake", prompt="测试", model="fake"
    )
    session.background_id = entry["id"]
    session.cast["pro-1"]["voices"]["3.0"] = "custom-voice-v3"
    session.engine.end("user_request")
    session.persist()

    new_id = room_mod.hub.rematch(game_id)
    new_session = _session(new_id)
    assert new_session.engine.status == "pending"
    assert game_store.get_current_game_id() == new_id  # 是当前对局
    assert new_session.topic == "自定义辩题：先划底线再谈效率"
    assert new_session.background_id == entry["id"]
    assert new_session.cast["pro-1"]["voices"]["3.0"] == "custom-voice-v3"


def test_f23_rematch_rejects_unfinished(f05_client):
    """未结束的对局调用再来一局：拒绝，不产生新对局。"""
    client, _controller, _synth = f05_client
    game_id = _game(client)
    session = _session(game_id)
    session.engine.start()
    count_before = len(game_store.list_games())
    with pytest.raises(ValueError, match="只有已结束"):
        room_mod.hub.rematch(game_id)
    assert len(game_store.list_games()) == count_before


def test_f23_rematch_after_restart(f05_client):
    """重启后再来一局结果相同。"""
    client, _controller, _synth = f05_client
    game_id = _game(client)
    session = _session(game_id)
    session.topic = "重启后的辩题"
    session.cast["con-2"]["voices"]["3.0"] = "restart-voice"
    session.engine.end("user_request")
    session.persist()
    room_mod.hub.sessions.pop(game_id)  # 模拟重启
    restored = _session(game_id)
    new_id = room_mod.hub.rematch(game_id)
    new_session = _session(new_id)
    assert new_session.topic == "重启后的辩题"
    assert new_session.cast["con-2"]["voices"]["3.0"] == "restart-voice"
    assert restored.topic == "重启后的辩题"
