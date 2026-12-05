"""阶段 5：房间通道协议与流水线测试（脚本化 LLM，不调真实服务）。"""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from duet_langgraph.config import reset_config
from duet_langgraph.main import create_app
from duet_langgraph.store import games as game_store
from duet_langgraph.store import library as library_store
from duet_langgraph.store import providers as provider_store
from duet_langgraph.ws import room as room_mod


@pytest.fixture()
def room_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    game_store.reset_for_test()
    # 假默认文字连接（指挥家与辩手共用）
    provider_store.add_connection(
        "text",
        {
            "name": "假文字",
            "baseUrl": "https://fake.llm/v1",
            "apiKey": "sk-fake",
            "model": "fake-model",
        },
    )

    # 脚本化 LLM：按提示词标记分流。发言要足够长（约 120 字），像真实发言一样消耗额度，
    # 否则速战预设的自由辩论额度要上百条话轮才能耗尽，测试跑不完一整场
    def scripted_llm():
        async def call(messages, temperature, max_tokens, thinking="off"):
            system = messages[0]["content"] if messages else ""
            user = messages[-1]["content"]
            if "最终裁决" in system:
                winner = "pro" if "效率" in user else "con"
                return json.dumps({"winner": winner, "reason": "立论更完整。"}), {
                    "input_tokens": 10
                }
            if "回答用户的提问" in system:
                return "现在对局正在进行，双方交锋集中在立论与自由辩论。", {"input_tokens": 10}
            if "选出下一位发言者" in user:
                return "con-1", {"input_tokens": 10}
            if "主持人" in system:
                return "（主持词）感谢各位观众。", {"input_tokens": 10}
            name = "正方一辩" if "正方一辩" in system else "辩手"
            body = "我们主张稳步推进，把效率与风险一起纳入评估，兼顾当下与长远。" * 2
            return f"{name}的观点陈述。{body}", {"input_tokens": 20}

        return call

    monkeypatch.setattr(room_mod, "_default_llm", scripted_llm)
    # F-03：选人调用替换为脚本替身（固定提交 con-1，不连真实服务）
    from testkit_room import install_fake_pick

    install_fake_pick(monkeypatch, "con-1")

    monkeypatch.setattr(room_mod, "VIEWER_LOST_TIMEOUT_S", 0.3)

    # 阶段 9 起指挥家走 Agent 循环；测试里替换为固定回复（不连真实模型）
    async def fake_conductor_query(**kwargs):
        from langchain_core.messages import AIMessage

        reply = "现在对局正在进行，双方交锋集中在立论与自由辩论。"
        on_event = kwargs.get("on_event")
        if on_event is not None:
            on_event({"type": "assistant", "content": reply})
        return list(kwargs["messages"]) + [AIMessage(content=reply)]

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


def _recv_until(ws, wanted: set[str], limit: int = 60) -> list[dict]:
    """收消息直到集齐 wanted 类型（或到达上限）。"""
    got: list[dict] = []
    seen: set[str] = set()
    while len(got) < limit:
        msg = json.loads(ws.receive_text())
        got.append(msg)
        if msg.get("type") == "event":
            seen.add(msg["event"]["type"])
        else:
            seen.add(msg.get("type"))
        if wanted and wanted <= seen:
            break
    return got


def _event_types(msgs: list[dict]) -> list[str]:
    return [m["event"]["type"] for m in msgs if m.get("type") == "event"]


def test_protocol_full_match_sequence(room_client):
    """验收 1：开始 → 主持 → 立论 → … → 宣布 → 结束 的事件序断言。"""
    game_id = _create_game(room_client, "debate-4v4-demo")
    with room_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        snap = json.loads(ws.receive_text())
        assert snap["type"] == "snapshot"
        assert snap["status"] == "pending"

        ws.send_text(json.dumps({"type": "start"}))
        # 开场主持 → 进入 opening → pro-1 生成 → display_command
        msgs = _recv_until(ws, {"display_command"}, limit=40)
        types = _event_types(msgs)
        # 发言事件在展示开始（提交点）才入账；展示指令前只有主持与阶段事件
        assert types == ["game_started", "host_message", "stage_entered"]
        cmd = next(m for m in msgs if m.get("type") == "display_command")
        assert cmd["roleId"] == "pro-1"
        assert "观点陈述。" in cmd["text"]

        # 立论两句：pro-1（display 已提交）与 con-1
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        msgs = _recv_until(ws, {"display_command"}, limit=40)
        # pro-1 提交事件 + game_update；随后 con-1 预生成并展示
        assert "speech" in _event_types(msgs)
        cmd2 = next(m for m in msgs if m.get("type") == "display_command")
        assert cmd2["roleId"] == "con-1"

        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        # 反方说完 → 攻辩 → 自由辩论（代选）直到额度耗尽 → 主持 → 总结 → 裁决提案
        got_pending = None
        for _ in range(600):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "event" and msg["event"]["type"] == "game_ended":
                break
            if msg.get("type") == "conductor_event" and msg.get("kind") == "pending":
                got_pending = msg["pending"]
                break
            if msg.get("type") == "display_command":
                ws.send_text(json.dumps({"type": "display_started"}))
                ws.send_text(json.dumps({"type": "display_ended"}))
        assert got_pending is not None, "应收到裁决待确认卡片"
        assert got_pending["kind"] == "verdict"
        assert got_pending["payload"]["winner"] in ("pro", "con")

        # 同意 → 主持宣布 → 结束
        ws.send_text(
            json.dumps(
                {"type": "resolve_pending", "pendingId": got_pending["id"], "approved": True}
            )
        )
        final = _recv_until(ws, {"game_ended", "game_update"}, limit=80)
        event_types = [m["event"]["type"] for m in final if m.get("type") == "event"]
        assert "verdict_confirmed" in event_types
        assert "game_ended" in event_types
        update = next(m for m in final if m.get("type") == "game_update")
        assert update["status"] == "ended"
        assert update["winner"] in ("pro", "con")
        assert update["statistics"] is not None


def test_pending_without_confirm_not_declared(room_client):
    """验收 4（前半）：未确认不宣布。"""
    game_id = _create_game(room_client, "debate-4v4-demo")
    with room_client.websocket_connect(f"/ws/room/{game_id}") as ws:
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
        # 对局停在裁决阶段等待确认；状态仍是 running
        session = room_mod.hub.get_session(game_id)
        assert session.engine.stage().id == "verdict"
        assert session.engine.status == "running"
        # 拒绝 → 重新裁决（带意见）→ 新的待确认
        ws.send_text(
            json.dumps(
                {
                    "type": "resolve_pending",
                    "pendingId": got_pending["id"],
                    "approved": False,
                    "note": "反方更好",
                }
            )
        )
        seen_rejected = False
        new_pending = None
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "event" and msg["event"]["type"] == "verdict_rejected":
                seen_rejected = True
            if msg.get("type") == "conductor_event" and msg.get("kind") == "pending":
                new_pending = msg["pending"]
                break
        assert seen_rejected
        assert new_pending is not None and new_pending["id"] != got_pending["id"]


def test_pipeline_single_pregenerate_and_no_steal(room_client):
    """验收 2（前半）：展示期间只预生成一条；下一条不抢占。"""
    game_id = _create_game(room_client, "debate-4v4-demo")
    with room_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        first_cmd = None
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command":
                first_cmd = msg
                break
        assert first_cmd is not None and first_cmd["roleId"] == "pro-1"
        session = room_mod.hub.get_session(game_id)
        # 展示中（未提交）：暂存即待提交内容，尚未预生成下一位（提交点在展示开始）
        assert session.displaying is not None and not session.displaying_committed
        assert session.staged is not None and session.staged["role_id"] == "pro-1"
        # 提交后：预生成下一位（con-1）并切换展示
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        deadline = time.time() + 3
        while time.time() < deadline and not (
            session.displaying is not None and session.displaying["role_id"] == "con-1"
        ):
            try:
                msg = json.loads(ws.receive_text(timeout=0.3))
                if msg.get("type") == "display_command":
                    ws.send_text(json.dumps({"type": "display_started"}))
                    ws.send_text(json.dumps({"type": "display_ended"}))
            except Exception:
                pass
        assert session.displaying is not None and session.displaying["role_id"] == "con-1"
        # con-1 提交（开场结束是阶段边界：提交后走主持过渡，不预生成）
        ws.send_text(json.dumps({"type": "display_started"}))
        deadline = time.time() + 3
        while time.time() < deadline and not session.displaying_committed:
            time.sleep(0.02)
        assert session.displaying_committed
        ws.send_text(json.dumps({"type": "display_ended"}))
        # 攻辩第一位 pro-2 开始展示
        deadline = time.time() + 3
        while time.time() < deadline and not (
            session.displaying is not None
            and session.displaying["role_id"] == "pro-2"
            and not session.displaying_committed
        ):
            time.sleep(0.02)
        assert session.displaying is not None and session.displaying["role_id"] == "pro-2"
        # pro-2 提交后：展示期间预生成下一位（con-2）暂存，不抢占展示位
        ws.send_text(json.dumps({"type": "display_started"}))
        deadline = time.time() + 3
        while time.time() < deadline and not (
            session.staged is not None and session.staged["role_id"] == "con-2"
        ):
            time.sleep(0.02)
        assert session.staged is not None and session.staged["role_id"] == "con-2"
        assert session.displaying is not None and session.displaying["role_id"] == "pro-2"
        ws.send_text(json.dumps({"type": "display_ended"}))


def test_pause_resume_no_loss_no_dup(room_client):
    """验收 2（中）：暂停冻结、恢复从冻结点继续，不重不漏。"""
    game_id = _create_game(room_client, "debate-4v4-demo")
    with room_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command":
                break
        ws.send_text(json.dumps({"type": "pause"}))
        session = room_mod.hub.get_session(game_id)
        deadline = time.time() + 2
        while time.time() < deadline and session.engine.status != "paused":
            try:
                ws.receive_text(timeout=0.2)
            except Exception:
                pass
        assert session.engine.status == "paused"
        staged_before = session.staged
        ws.send_text(json.dumps({"type": "resume"}))
        deadline = time.time() + 2
        while time.time() < deadline and session.engine.status != "running":
            try:
                ws.receive_text(timeout=0.2)
            except Exception:
                pass
        assert session.engine.status == "running"
        # 暂存内容保留（已生成的句子不丢）
        assert session.staged == staged_before or staged_before is None
        # 展示可以继续提交（不重不漏：一句话只提交一次）
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        speech_events = [e for e in session.engine.events if e.type == "speech"]
        assert len(speech_events) == 1


def test_reconnect_snapshot_and_viewer_lost_pause(room_client, monkeypatch):
    """验收 2（后）：断线重连拿快照续播；断开 15 秒自动暂停。"""
    game_id = _create_game(room_client, "debate-4v4-demo")
    with room_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command":
                break
    # 断开（不发送 display_started）
    time.sleep(0.5)  # 超过 0.3s 的 viewer_lost 计时
    session = room_mod.hub.get_session(game_id)
    assert session.engine.status == "paused"
    assert session.engine.pause_reason == "viewer_lost"

    # 重连：拿到快照（对局暂停、行动者、完整事件）
    with room_client.websocket_connect(f"/ws/room/{game_id}") as ws2:
        snap = json.loads(ws2.receive_text())
        assert snap["type"] == "snapshot"
        assert snap["status"] == "paused"
        assert snap["pauseReason"] == "viewer_lost"
        assert len(snap["events"]) == len(session.engine.events)
        assert snap["actor"] == "pro-1"


def test_create_pending_and_rematch(room_client):
    """验收 5：从预设创建进入待开始；已结束的对局再来一局生成新的待开始对局。"""
    game_id = _create_game(room_client)
    with room_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        snap = json.loads(ws.receive_text())
        assert snap["status"] == "pending"
    new_id = _create_game(room_client)
    assert new_id != game_id
    # 未结束的对局不能再来一局（F-23）
    resp = room_client.post(f"/api/games/{game_id}/rematch")
    assert resp.status_code == 400
    # 结束后可以再来一局
    session = room_mod.hub.get_session(game_id)
    session.engine.end("user_request")
    session.persist()
    resp = room_client.post(f"/api/games/{game_id}/rematch")
    assert resp.status_code == 200
    rematch_id = resp.json()["gameId"]
    assert rematch_id != game_id
    row = game_store.load_game(rematch_id)
    assert row["status"] == "pending"


def test_persisted_detail_api(room_client):
    """验收 7：刷新后对局仍在；详情接口可读完整事件。"""
    game_id = _create_game(room_client, "debate-4v4-demo")
    with room_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "display_command":
                break
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        session = room_mod.hub.get_session(game_id)
        deadline = time.time() + 2
        while time.time() < deadline and not any(e.type == "speech" for e in session.engine.events):
            try:
                ws.receive_text(timeout=0.2)
            except Exception:
                pass
    # 连接已断；直接查详情接口（内存会话仍在）
    detail = room_client.get(f"/api/games/{game_id}").json()
    assert detail["gameId"] == game_id
    event_types = [e["type"] for e in detail["events"]]
    assert "game_started" in event_types and "speech" in event_types
    # 列表也在
    listing = room_client.get("/api/games").json()["games"]
    assert any(g["id"] == game_id for g in listing)


def test_delete_only_ended(room_client):
    """未结束不可删除；已结束可删（AC-10 的接口部分）。"""
    game_id = _create_game(room_client)
    resp = room_client.delete(f"/api/games/{game_id}")
    assert resp.status_code == 400
    # 跑完一场再删
    with room_client.websocket_connect(f"/ws/room/{game_id}") as ws:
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
        ws.send_text(
            json.dumps(
                {"type": "resolve_pending", "pendingId": got_pending["id"], "approved": True}
            )
        )
        for _ in range(40):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "game_update" and msg.get("status") == "ended":
                break
    resp = room_client.delete(f"/api/games/{game_id}")
    assert resp.status_code == 200
    assert room_client.get(f"/api/games/{game_id}").status_code == 404


def test_library_endpoints(room_client):
    """角色库/玩法预设只读接口（播种生效）。"""
    chars = room_client.get("/api/library/characters").json()["characters"]
    assert len(chars) == 8
    assert {c["slot"] for c in chars} == {
        "pro-1",
        "pro-2",
        "pro-3",
        "pro-4",
        "con-1",
        "con-2",
        "con-3",
        "con-4",
    }
    presets = room_client.get("/api/library/presets").json()["presets"]
    assert {p["id"] for p in presets} == {"debate-4v4-standard", "debate-4v4-demo"}
    detail = room_client.get("/api/library/presets/debate-4v4-demo").json()["preset"]
    assert detail["rulesPackage"]["formatVersion"] == "duet-rules-v1"


def test_conductor_chat_reply(room_client):
    """指挥家对话通道：回话进入工作记录并广播。"""
    game_id = _create_game(room_client)
    with room_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "conductor_chat", "text": "现在是什么局面？"}))
        reply = None
        for _ in range(10):
            msg = json.loads(ws.receive_text())
            if msg.get("type") == "conductor_event" and msg.get("kind") == "reply":
                reply = msg["text"]
                break
        assert reply and "对局" in reply
        chats = room_client.get(f"/api/conductor/chats?gameId={game_id}").json()["chats"]
        assert any(c["role"] == "user" for c in chats)
        assert any(c["role"] == "conductor" for c in chats)
