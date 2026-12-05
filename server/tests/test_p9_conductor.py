"""阶段 9：指挥家（一）自由创建与对局管理测试。

所有工具调用都经「假 Agent」在应用事件循环内执行（与真实指挥家同一路径），
覆盖：规则校验拦截、从规则包创建待开始对局、保存预设确认卡片（同意入库/不同意不入库）、
开始/暂停/继续直接执行、结束/删除走确认卡片、再来一局、切换当前对局、
工具事件进入工作记录、game_changed 广播。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from duet_langgraph.config import reset_config
from duet_langgraph.main import create_app
from duet_langgraph.store import games as game_store
from duet_langgraph.store import library as library_store
from duet_langgraph.store import providers as provider_store
from duet_langgraph.ws import room as room_mod


@pytest.fixture()
def conductor_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    game_store.reset_for_test()
    provider_store.add_connection(
        "text",
        {"name": "假文字", "baseUrl": "https://fake.llm/v1", "apiKey": "sk", "model": "m"},
    )

    def scripted_llm():
        async def call(messages, temperature, max_tokens, thinking="off"):
            if "主持人" in messages[0]["content"]:
                return "（主持词）", {"input_tokens": 10}
            return "辩手发言。", {"input_tokens": 20}

        return call

    monkeypatch.setattr(room_mod, "_default_llm", scripted_llm)
    # F-03：选人调用替换为脚本替身（固定提交 con-1，不连真实服务）
    from testkit_room import install_fake_pick

    install_fake_pick(monkeypatch, "con-1")

    monkeypatch.setattr(room_mod, "VIEWER_LOST_TIMEOUT_S", 60)
    library_store.seed_builtins()
    with TestClient(create_app()) as client:
        yield client
    game_store.reset_for_test()
    reset_config()


def _create_game(client: TestClient, preset_id: str = "debate-4v4-demo") -> str:
    resp = client.post("/api/games", json={"presetId": preset_id})
    assert resp.status_code == 200
    return resp.json()["gameId"]


def _valid_package(preset_id: str = "debate-4v4-demo") -> dict:
    preset = library_store.get_preset(preset_id)
    assert preset is not None
    return preset["rulesPackage"]


def _invalid_package() -> dict:
    pkg = json.loads(json.dumps(_valid_package()))
    pkg["formatVersion"] = "duet-rules-v0"
    return pkg


def _session(game_id: str):
    session = room_mod.hub.get_session(game_id)
    assert session is not None
    return session


def _install_fake_agent(monkeypatch, rules: dict[str, list[tuple[str, dict]]], reply: str) -> None:
    """按用户消息关键词触发一串真实工具调用（工具跑在应用事件循环里）。"""

    async def fake_query(**kwargs):
        from langchain_core.messages import AIMessage

        tools = kwargs["tools"]
        on_event = kwargs["on_event"]
        text = str(kwargs["messages"][-1].content)
        plan: list[tuple[str, dict[str, Any]]] = []
        for key, actions in rules.items():
            if key in text:
                plan = actions
                break
        for name, args in plan:
            tool = tools[name]
            on_event(
                {
                    "type": "tool_call",
                    "name": name,
                    "args": args,
                    "summary": tool.summarize(tool.args_schema(**args)),
                }
            )
            try:
                result = await tool.run(tool.args_schema(**args))
            except Exception as e:  # noqa: BLE001 —— 与真实循环一致：错误回灌
                result = f"执行失败：{e}"
                on_event(
                    {"type": "tool_result", "name": name, "ok": False, "summary": result[:100]}
                )
                continue
            on_event({"type": "tool_result", "name": name, "ok": True, "summary": result[:100]})
        return list(kwargs["messages"]) + [AIMessage(content=reply)]

    monkeypatch.setattr(room_mod, "_conductor_query", fake_query)


def _chat(ws, text: str) -> None:
    ws.send_text(json.dumps({"type": "conductor_chat", "text": text}))


def _read_until_reply(ws) -> tuple[str, list[str], str | None, list[dict]]:
    """读到指挥家最终回复；返回 (回复, 工作记录行, game_changed id, 途经的确认卡片)。"""
    works: list[str] = []
    pendings: list[dict] = []
    changed = None
    for _ in range(80):
        msg = json.loads(ws.receive_text())
        if msg.get("type") == "conductor_event":
            if msg.get("kind") == "work":
                works.append(str(msg.get("text", "")))
            if msg.get("kind") == "pending":
                pendings.append(msg["pending"])
            if msg.get("kind") == "reply":
                return str(msg.get("text", "")), works, changed, pendings
        if msg.get("type") == "game_changed":
            changed = str(msg.get("gameId"))
    raise AssertionError("没等到指挥家回复")


def _read_until_pending(ws, kind: str) -> dict:
    for _ in range(60):
        msg = json.loads(ws.receive_text())
        if msg.get("type") == "conductor_event" and msg.get("kind") == "pending":
            pending = msg["pending"]
            if pending.get("kind") == kind:
                return pending
    raise AssertionError(f"没等到 {kind} 确认卡片")


def _read_until_work(ws, needle: str) -> None:
    for _ in range(40):
        msg = json.loads(ws.receive_text())
        if msg.get("type") == "conductor_event" and msg.get("kind") == "work":
            if needle in str(msg.get("text", "")):
                return
    raise AssertionError(f"没等到工作记录：{needle}")


def test_validate_gates_creation(conductor_client, monkeypatch):
    """未通过校验的规则包不能创建对局；通过后创建待开始对局并切为当前。"""
    game_id = _create_game(conductor_client)
    _install_fake_agent(
        monkeypatch,
        {
            "坏包": [
                ("create_game_from_rules", {"name": "坏包对局", "rulesPackage": _invalid_package()})
            ],
            "好包": [
                ("validate_rules", {"rulesPackage": _valid_package()}),
                (
                    "create_game_from_rules",
                    {
                        "name": "自定义演示",
                        "topic": "先有鸡还是先有蛋",
                        "rulesPackage": _valid_package(),
                    },
                ),
            ],
        },
        reply="好的。",
    )
    with conductor_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        _chat(ws, "用这个坏包建一局")
        reply, works, changed, pendings = _read_until_reply(ws)
        assert changed is None  # 未创建
        assert any("未通过校验" in w or "⚠️" in w for w in works)

        _chat(ws, "用这个好包建一局")
        reply, works, changed, pendings = _read_until_reply(ws)
        assert changed is not None
        row = game_store.load_game(changed)
        assert row is not None and row["status"] == "pending"
        assert game_store.get_current_game_id() == changed
        assert _session(changed).topic == "先有鸡还是先有蛋"
        assert any("validate_rules" in w for w in works)


def test_save_preset_confirm_card(conductor_client, monkeypatch):
    """保存预设走确认卡片：同意入库、不同意不入库。"""
    game_id = _create_game(conductor_client)
    pkg = _valid_package()
    _install_fake_agent(
        monkeypatch,
        {
            "保存预设": [
                ("save_preset", {"name": "我的玩法", "topic": "测试辩题", "rulesPackage": pkg})
            ]
        },
        reply="已请求保存，请确认。",
    )
    with conductor_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        # 同意 → 入库
        _chat(ws, "帮我保存预设")
        reply, works, _, pendings = _read_until_reply(ws)
        pending = next(
            p
            for p in pendings
            if p["kind"] == "tool_call" and p["payload"].get("tool") == "save_preset"
        )
        ws.send_text(
            json.dumps({"type": "resolve_pending", "pendingId": pending["id"], "approved": True})
        )
        _read_until_work(ws, "玩法预设已保存")
        assert any(p["name"] == "我的玩法" for p in library_store.list_presets())

        # 不同意 → 不入库
        _chat(ws, "请再帮我保存预设一次")
        reply, works, _, pendings2 = _read_until_reply(ws)
        pending2 = next(
            p
            for p in pendings2
            if p["kind"] == "tool_call" and p["payload"].get("tool") == "save_preset"
        )
        ws.send_text(
            json.dumps({"type": "resolve_pending", "pendingId": pending2["id"], "approved": False})
        )
        _read_until_work(ws, "用户不同意执行")
        assert len([p for p in library_store.list_presets() if p["name"] == "我的玩法"]) == 1


def test_start_pause_resume_end_delete(conductor_client, monkeypatch):
    """开始/暂停/继续直接执行；结束与删除走确认卡片。"""
    game_id = _create_game(conductor_client)
    _install_fake_agent(
        monkeypatch,
        {
            "开始": [("start_game", {})],
            "暂停": [("pause_game", {})],
            "继续": [("resume_game", {})],
            "结束": [("end_game", {"reason": "用户想提前结束"})],
            "删除": [("delete_game", {"gameId": game_id})],
        },
        reply="处理好了。",
    )
    with conductor_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        _chat(ws, "开始这局吧")
        _read_until_reply(ws)
        assert _session(game_id).engine.status == "running"

        _chat(ws, "暂停一下")
        _read_until_reply(ws)
        assert _session(game_id).engine.status == "paused"

        _chat(ws, "继续吧")
        _read_until_reply(ws)
        assert _session(game_id).engine.status == "running"

        _chat(ws, "结束这局")
        _, _, _, pendings = _read_until_reply(ws)
        pending = next(
            p
            for p in pendings
            if p["kind"] == "tool_call" and p["payload"].get("tool") == "end_game"
        )
        ws.send_text(
            json.dumps({"type": "resolve_pending", "pendingId": pending["id"], "approved": True})
        )
        _read_until_work(ws, "对局已结束")
        assert _session(game_id).engine.status == "ended"

        _chat(ws, "删除这局")
        _, _, _, pendings2 = _read_until_reply(ws)
        pending2 = next(
            p
            for p in pendings2
            if p["kind"] == "tool_call" and p["payload"].get("tool") == "delete_game"
        )
        ws.send_text(
            json.dumps({"type": "resolve_pending", "pendingId": pending2["id"], "approved": True})
        )
        _read_until_work(ws, "对局已删除")
        assert game_store.load_game(game_id) is None


def test_rematch_and_switch(conductor_client, monkeypatch):
    """再来一局与切换当前对局（后者自动暂停原进行中的对局）。"""
    game_a = _create_game(conductor_client)
    # F-23：只有已结束的对局可以再来一局——先结束 game_a
    _session(game_a).engine.end("user_request")
    _session(game_a).persist()
    _install_fake_agent(
        monkeypatch,
        {
            "再来": [("rematch", {})],
            "开新局": [("start_game", {})],
            "切回": [("switch_game", {"gameId": game_a})],
        },
        reply="好了。",
    )
    with conductor_client.websocket_connect(f"/ws/room/{game_a}") as ws:
        ws.receive_text()
        _chat(ws, "再来一局")
        _, _, changed, _ = _read_until_reply(ws)
        assert changed is not None
        new_id = changed
        assert game_store.load_game(new_id)["status"] == "pending"

        # 打开新局的房间并开始（fake agent 按关键词开新局）
        with conductor_client.websocket_connect(f"/ws/room/{new_id}") as ws2:
            ws2.receive_text()
            _install_fake_agent(
                monkeypatch, {"开新局": [("start_game", {"gameId": new_id})]}, reply="开好了。"
            )
            _chat(ws2, "开新局")
            _read_until_reply(ws2)
            assert _session(new_id).engine.status == "running"

        # 在原局房间切回 game_a：新局自动暂停
        _install_fake_agent(
            monkeypatch, {"切回": [("switch_game", {"gameId": game_a})]}, reply="切回来了。"
        )
        _chat(ws, "切回原来的对局")
        _, _, changed2, _ = _read_until_reply(ws)
        assert changed2 == game_a
        assert game_store.get_current_game_id() == game_a
        assert _session(new_id).engine.status == "paused"


def test_agent_turn_tools_into_work_log(conductor_client, monkeypatch):
    """工具真实执行、工具事件进工作记录、创建对局广播 game_changed。"""
    _install_fake_agent(
        monkeypatch,
        {
            "建一局": [
                ("read_guide", {}),
                ("validate_rules", {"rulesPackage": _valid_package()}),
                (
                    "create_game_from_rules",
                    {"name": "指挥家新局", "topic": "测试主题", "rulesPackage": _valid_package()},
                ),
            ]
        },
        reply="已经按你的想法建好了新对局，规则包校验通过，随时可以开始。",
    )
    game_id = _create_game(conductor_client)
    with conductor_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        _chat(ws, "帮我按这个规则包建一局辩论")
        reply, works, changed, _ = _read_until_reply(ws)
        assert "新对局" in reply
        assert changed is not None
        assert any("read_guide" in line for line in works)
        assert any("create_game_from_rules" in line for line in works)
        # 工作记录已落库（tool 行 + 指挥家回复）
        chats = game_store.load_conductor_chats(game_id)
        assert any(c["role"] == "tool" for c in chats)
        assert any(c["role"] == "conductor" and "新对局" in c["content"] for c in chats)
        assert game_store.load_game(changed)["status"] == "pending"


def test_delete_requires_ended(conductor_client, monkeypatch):
    """未结束的对局不能删除（工具直接拒绝，无确认卡片）。"""
    game_id = _create_game(conductor_client)
    _install_fake_agent(
        monkeypatch, {"删除": [("delete_game", {"gameId": game_id})]}, reply="删不了。"
    )
    with conductor_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        _chat(ws, "删除这局")
        _, works, changed, _ = _read_until_reply(ws)
        # 工具结果行应提示只能删已结束的
        chats = game_store.load_conductor_chats(game_id)
        assert any("只能删除已结束的对局" in c["content"] for c in chats)
        assert changed is None
