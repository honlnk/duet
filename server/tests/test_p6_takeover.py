"""阶段 6：文字接管测试（脚本化 LLM，不调真实服务）。

覆盖：接管作废未开口暂存与在途生成、展示中被接管这句说完才生效、
用户发言入记忆且比赛继续、等待用户期间不预生成、未轮到发言报错、
快照余额字数、自由辩论当值指定下一位。
"""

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
def takeover_client(tmp_path, monkeypatch):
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

    def scripted_llm():
        async def call(messages, temperature, max_tokens, thinking="off"):
            system = messages[0]["content"] if messages else ""
            user = messages[-1]["content"]
            if "最终裁决" in system:
                winner = "pro" if "效率" in user else "con"
                return json.dumps({"winner": winner, "reason": "立论更完整。"}), {
                    "input_tokens": 10
                }
            if "主持人" in system:
                return "（主持词）感谢各位观众。", {"input_tokens": 10}
            name = "正方一辩" if "正方一辩" in system else "辩手"
            body = "我们主张稳步推进，把效率与风险一起纳入评估，兼顾当下与长远。" * 2
            return f"{name}的观点陈述。{body}", {"input_tokens": 20}

        return call

    seen_history: list[str] = []

    def recording_llm():
        base = scripted_llm()

        async def call(messages, temperature, max_tokens, thinking="off"):
            system = messages[0]["content"] if messages else ""
            if "反方一辩" in system:
                seen_history.clear()
                seen_history.extend(
                    str(m.get("content", ""))
                    for m in messages
                    if m.get("role") in ("user", "assistant")
                )
            return await base(messages, temperature, max_tokens, thinking)

        return call

    room_mod._default_llm = recording_llm
    # F-03：选人调用替换为脚本替身（固定提交 con-1，不连真实服务）
    from testkit_room import install_fake_pick

    install_fake_pick(monkeypatch, "con-1")

    room_mod.VIEWER_LOST_TIMEOUT_S = 60
    library_store.seed_builtins()
    with TestClient(create_app()) as client:
        yield client, seen_history
    game_store.reset_for_test()
    reset_config()


def _create_game(client: TestClient) -> str:
    resp = client.post("/api/games", json={"presetId": "debate-4v4-demo"})
    assert resp.status_code == 200
    return resp.json()["gameId"]


def _recv(ws, timeout_s: float = 3.0) -> dict | None:
    """带超时的收消息：后台线程持续读取入队，超时返回 None 不阻塞用例。"""
    if not hasattr(ws, "_duet_reader"):
        import queue
        import threading

        q: queue.Queue = queue.Queue()

        def run():
            while True:
                try:
                    q.put(json.loads(ws.receive_text()))
                except Exception:  # noqa: BLE001
                    q.put(None)
                    break

        threading.Thread(target=run, daemon=True).start()
        ws._duet_reader = q  # type: ignore[attr-defined]
    try:
        return ws._duet_reader.get(timeout=timeout_s)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return None


def _recv_until_display(ws, limit: int = 40) -> dict:
    for _ in range(limit):
        msg = json.loads(ws.receive_text())
        if msg.get("type") == "display_command":
            return msg
    raise AssertionError("没等到 display_command")


def _recv_until_ai_display(ws, limit: int = 60) -> dict:
    """等下一条 AI 发言的展示指令（跳过用户发言的纯文字回显，F-02）。"""
    for _ in range(limit):
        msg = json.loads(ws.receive_text())
        if msg.get("type") == "display_command" and not msg.get("userSpeech"):
            return msg
    raise AssertionError("没等到 AI 的 display_command")


def _respond_all_displays(ws, rounds: int) -> None:
    """应答所有展示指令直到 rounds 个发言完成（提交点流程）。"""
    for _ in range(rounds * 20):
        msg = json.loads(ws.receive_text())
        if msg.get("type") == "display_command":
            ws.send_text(json.dumps({"type": "display_started"}))
            ws.send_text(json.dumps({"type": "display_ended"}))
            rounds -= 1
            if rounds == 0:
                return


def test_takeover_discards_unspoken_staged(takeover_client):
    """接管"已预生成未开口"的角色：暂存作废、在途生成作废、轮到时等用户。"""
    client, _ = takeover_client
    game_id = _create_game(client)
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        cmd = _recv_until_display(ws)
        assert cmd["roleId"] == "pro-1"
        session = room_mod.hub.get_session(game_id)
        # pro-1 展示提交 → con-1 预生成（此刻 con-1 尚未开口）
        ws.send_text(json.dumps({"type": "display_started"}))
        deadline = time.time() + 3
        while time.time() < deadline and session.engine.current_actor() != "con-1":
            time.sleep(0.02)
        deadline = time.time() + 3
        while time.time() < deadline and not (
            session.staged is not None and session.staged["role_id"] == "con-1"
        ):
            time.sleep(0.02)
        assert session.staged is not None and session.staged["role_id"] == "con-1"
        # 接管 con-1（正在展示的是 pro-1）：暂存作废
        ws.send_text(json.dumps({"type": "takeover", "roleId": "con-1"}))
        deadline = time.time() + 2
        while time.time() < deadline and session.staged is not None:
            time.sleep(0.02)
        assert session.staged is None
        assert session.generate_task is None and session.generate_role is None
        # pro-1 展示结束 → con-1（用户）当值，不再出展示指令
        ws.send_text(json.dumps({"type": "display_ended"}))
        deadline = time.time() + 2
        while time.time() < deadline and session.engine.controller_of_actor() != "user":
            time.sleep(0.02)
        time.sleep(0.3)
        assert session.generate_task is None and session.staged is None
        # 用户以 con-1 身份发言：立论完成 → 主持 → 攻辩 pro-2 接上
        # （先收到自己发言的纯文字回显展示，F-02；跳过后才是 AI 的展示）
        ws.send_text(
            json.dumps({"type": "submit_speech", "text": "反方一辩认为：先划底线再谈效率。"})
        )
        echo = _recv_until_display(ws, limit=60)
        assert echo["userSpeech"] is True and echo["roleId"] == "con-1"
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        cmd2 = _recv_until_ai_display(ws, limit=60)
        assert cmd2["roleId"] == "pro-2"


def test_takeover_during_display_speech_commits_once(takeover_client):
    """正在发言的角色被接管：这句说完才生效（提交恰好一次）。"""
    client, _ = takeover_client
    game_id = _create_game(client)
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        cmd = _recv_until_display(ws)
        assert cmd["roleId"] == "pro-1"
        session = room_mod.hub.get_session(game_id)
        # 展示未提交时接管正在发言的 pro-1
        ws.send_text(json.dumps({"type": "takeover", "roleId": "pro-1"}))
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        deadline = time.time() + 2
        while time.time() < deadline and not any(e.type == "speech" for e in session.engine.events):
            time.sleep(0.02)
        speeches = [e for e in session.engine.events if e.type == "speech"]
        assert len(speeches) == 1  # 不重不漏
        # 展示的是 pro-1 自己（接管前的这句），提交后轮到 con-1（AI）
        assert speeches[0].source == "pro-1"
        assert session.engine.current_actor() == "con-1"
        assert session.engine.controller_of_actor() == "ai"
        # 但 pro-1 已在用户手里，下次轮到 pro-1 时应等待用户
        assert session.engine.controller_of("pro-1") == "user"


def test_user_speech_memory_and_release_continues(takeover_client):
    """用户以接管角色发言；交还后 AI 以同一角色发言时带着用户说过的话。"""
    client, seen_history = takeover_client
    game_id = _create_game(client)
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        session = room_mod.hub.get_session(game_id)
        cmd = _recv_until_display(ws)
        assert cmd["roleId"] == "pro-1"
        # pro-1 展示未提交时先接管 con-1（避免 con-1 先被 AI 预生成抢占）
        ws.send_text(json.dumps({"type": "takeover", "roleId": "con-1"}))
        # pro-1 正常 AI 发言
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        deadline = time.time() + 3
        while time.time() < deadline and session.engine.current_actor() != "con-1":
            time.sleep(0.02)
        # 用户以 con-1 身份文字发言
        ws.send_text(json.dumps({"type": "submit_speech", "text": "风险优先，先划底线再谈效率。"}))
        deadline = time.time() + 3
        while time.time() < deadline and session.engine.current_actor() != "pro-2":
            time.sleep(0.02)
        assert session.engine.current_actor() == "pro-2"
        # 用户的话已进入 con-1 的记忆（自己的 assistant 消息）
        own = session.memory.context_messages("con-1")
        assert any("先划底线" in str(m.get("content")) for m in own)
        # 交还：自由辩论再轮到 con-1 时，AI 生成的历史里带着用户的话
        ws.send_text(json.dumps({"type": "release", "roleId": "con-1"}))
        deadline = time.time() + 10
        while time.time() < deadline:
            if seen_history:
                break
            msg = _recv(ws, timeout_s=0.5)
            if msg is None:
                continue
            if msg.get("type") == "display_command":
                ws.send_text(json.dumps({"type": "display_started"}))
                ws.send_text(json.dumps({"type": "display_ended"}))
            if msg.get("type") == "error":
                break
        assert seen_history, "交还后 AI 生成应携带记忆历史"
        assert any("先划底线" in h for h in seen_history), f"history={seen_history}"


def test_wait_user_no_pregenerate_and_allowed_chars(takeover_client):
    """等待用户期间不预生成；快照给出余额字数。"""
    client, _ = takeover_client
    game_id = _create_game(client)
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        cmd = _recv_until_display(ws)
        assert cmd["roleId"] == "pro-1"
        session = room_mod.hub.get_session(game_id)
        # pro-1 还在展示（未提交）时就接管 con-1：预生成被提交后的"等待用户"挡住
        ws.send_text(json.dumps({"type": "takeover", "roleId": "con-1"}))
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        deadline = time.time() + 2
        while time.time() < deadline and session.engine.current_actor() != "con-1":
            time.sleep(0.02)
        assert session.engine.controller_of_actor() == "user"
        time.sleep(0.3)  # 给"不该发生"的预生成留出暴露窗口
        assert session.generate_task is None
        assert session.staged is None
        # 用户当值快照带余额字数
        detail = client.get(f"/api/games/{game_id}").json()
        assert detail["allowedChars"] is not None and detail["allowedChars"] > 0
        assert detail["stageTotalSec"] is not None


def test_submit_when_not_your_turn_rejected(takeover_client):
    """未轮到时提交发言：报错，不入事件流。"""
    client, _ = takeover_client
    game_id = _create_game(client)
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        _recv_until_display(ws)
        session = room_mod.hub.get_session(game_id)
        ws.send_text(json.dumps({"type": "display_started"}))
        ws.send_text(json.dumps({"type": "display_ended"}))
        deadline = time.time() + 2
        while time.time() < deadline and session.engine.current_actor() != "con-1":
            time.sleep(0.02)
        before = len(session.engine.events)
        # con-1 是 AI，此刻提交发言应被拒（错误在若干广播之后到达）
        ws.send_text(json.dumps({"type": "submit_speech", "text": "抢跑发言。"}))
        reply = None
        for _ in range(20):
            msg = _recv(ws, timeout_s=2.0)
            if msg is not None and msg.get("type") == "error":
                reply = msg
                break
        assert reply is not None and "不由用户控制" in str(reply.get("detail"))
        assert len(session.engine.events) == before


def test_assign_next_as_user_in_free_stage(takeover_client):
    """自由辩论当值时可指定下一位，提交时生效。"""
    client, _ = takeover_client
    game_id = _create_game(client)
    with client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"type": "start"}))
        session = room_mod.hub.get_session(game_id)
        # 快进：应答立论两句 + 攻辩四句，直到进入自由辩论
        deadline = time.time() + 10
        while time.time() < deadline:
            msg = _recv(ws, timeout_s=0.5)
            if msg is None:
                continue
            if msg.get("type") == "display_command":
                ws.send_text(json.dumps({"type": "display_started"}))
                ws.send_text(json.dumps({"type": "display_ended"}))
            st = session.engine.stage()
            if st is not None and st.action.kind == "free":
                break
        else:
            raise AssertionError("没进入自由辩论")
        # 接管当前行动者，指定 con-3 为下一位，然后发言
        actor = session.engine.current_actor()
        assert actor is not None
        ws.send_text(json.dumps({"type": "takeover", "roleId": actor}))
        ws.send_text(json.dumps({"type": "assign_next", "roleId": "con-3"}))
        ws.send_text(
            json.dumps({"type": "submit_speech", "text": "我来总结一句，下面请反方三辩。"})
        )
        deadline = time.time() + 3
        while time.time() < deadline and session.engine.current_actor() != "con-3":
            time.sleep(0.02)
        assert session.engine.current_actor() == "con-3"
