"""阶段 10：指挥家（二）测试——编排指示、授权确认全表、生图工具、密钥隔离。

覆盖：
- 主持发言与编排指示两种消息：事件/记忆/上下文表现不同；
- 定向主持发言只进入接收者记忆；
- 编排指示按行动、阶段、事件、手动撤销结束，且不进入长期记忆；
- 授权闸门：指挥家提出 → 确认卡片；同意按原始参数执行；不同意记录意见不执行；
- 自纠重试不能绕过授权；
- 指挥家工具读不到密钥；
- 生图工具：确认后才生成入库并应用（形象/背景）。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from duet_langgraph.config import reset_config
from duet_langgraph.main import create_app
from duet_langgraph.store import games as game_store
from duet_langgraph.store import library as library_store
from duet_langgraph.store import materials as material_store
from duet_langgraph.store import providers as provider_store
from duet_langgraph.ws import conductor_tools
from duet_langgraph.ws import room as room_mod

SECRET = "sk-super-secret-should-never-leak"


@pytest.fixture()
def p10_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    game_store.reset_for_test()
    provider_store.add_connection(
        "text",
        {"name": "假文字", "baseUrl": "https://fake.llm/v1", "apiKey": "sk", "model": "m"},
    )
    provider_store.add_connection(
        "image",
        {
            "name": "假生图",
            "baseUrl": "https://fake.image/v1",
            "apiKey": SECRET,
            "model": "fake-image",
        },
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
    material_store.seed_builtins()
    with TestClient(create_app()) as client:
        yield client
    game_store.reset_for_test()
    reset_config()


def _create_game(client: TestClient, preset_id: str = "debate-4v4-demo") -> str:
    resp = client.post("/api/games", json={"presetId": preset_id})
    assert resp.status_code == 200
    return resp.json()["gameId"]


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
                    "summary": tool.describe(tool.args_schema(**args)),
                }
            )
            try:
                result = await tool.run(tool.args_schema(**args))
            except Exception as e:  # noqa: BLE001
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


def _read_until_reply(ws) -> tuple[str, list[str], list[dict]]:
    works: list[str] = []
    pendings: list[dict] = []
    for _ in range(100):
        msg = json.loads(ws.receive_text())
        if msg.get("type") == "conductor_event":
            if msg.get("kind") == "work":
                works.append(str(msg.get("text", "")))
            if msg.get("kind") == "pending":
                pendings.append(msg["pending"])
            if msg.get("kind") == "reply":
                return str(msg.get("text", "")), works, pendings
    raise AssertionError("没等到指挥家回复")


def _read_until_work(ws, needle: str) -> dict:
    for _ in range(60):
        msg = json.loads(ws.receive_text())
        if msg.get("type") == "conductor_event" and msg.get("kind") == "work":
            if needle in str(msg.get("text", "")):
                return msg
    raise AssertionError(f"没等到工作记录：{needle}")


def _start(ws) -> None:
    ws.receive_text()  # snapshot
    ws.send_text(json.dumps({"type": "start"}))
    for _ in range(40):
        msg = json.loads(ws.receive_text())
        if msg.get("type") == "display_command":
            return
    raise AssertionError("没等到首次展示")


def _tools(session, *, authorized: bool = False) -> dict[str, Any]:
    return conductor_tools.build_conductor_tools(session, room_mod.hub, authorized=authorized)[0]


def _call(session, name: str, args: dict[str, Any], *, authorized: bool = False) -> str:
    tool = _tools(session, authorized=authorized)[name]
    return asyncio.run(tool.run(tool.args_schema(**args)))


def _memory_text(session, role_id: str) -> str:
    return "\n".join(m.content for m in session.memory.memory_of(role_id).messages)


def test_host_speech_and_directive_distinct(p10_client, monkeypatch):
    """主持发言进事件与记忆；编排指示只进上下文，两者工作记录可区分。"""
    game_id = _create_game(p10_client)
    _install_fake_agent(
        monkeypatch,
        {
            "主持一下": [("host_speech", {"text": "请双方注意节奏。", "visibility": "public"})],
            "编排": [
                (
                    "set_directive",
                    {
                        "text": "多用具体数据",
                        "target": "all",
                        "expiry": "actions",
                        "count": 2,
                        "basis": "user",
                    },
                )
            ],
        },
        reply="好。",
    )
    with p10_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        _start(ws)
        session = _session(game_id)
        before = len(session.memory.memory_of("pro-1").messages)

        _chat(ws, "你主持一下")
        _, works, _ = _read_until_reply(ws)
        assert any("主持发言" in w for w in works)
        assert session.memory.memory_of("pro-1").messages[-1].content.startswith("主持人：")
        assert len(session.memory.memory_of("pro-1").messages) == before + 1
        assert session.engine.events[-1].type == "host_message"

        before = len(session.memory.memory_of("pro-1").messages)
        _chat(ws, "加一条编排")
        _, works, _ = _read_until_reply(ws)
        assert any("编排指示" in w for w in works)
        directives = game_store.list_directives(game_id)
        assert len(directives) == 1 and directives[0]["text"] == "多用具体数据"
        # 不进入长期记忆
        assert len(session.memory.memory_of("pro-1").messages) == before
        # 注入后续生成上下文
        brief = room_mod.build_brief(session, "pro-1")
        assert "多用具体数据" in brief.orchestrations
        # 快照顶部提示可见
        snap = room_mod._snapshot_payload(session)
        assert any(d["id"] == directives[0]["id"] for d in snap["directives"])


def test_directed_host_speech_only_receiver_memory(p10_client):
    """定向主持发言只进入接收者记忆。"""
    game_id = _create_game(p10_client)
    session = _session(game_id)
    session.engine.start()
    result = _call(
        session,
        "host_speech",
        {"text": "注意你的时间。", "visibility": "role", "roleId": "con-1"},
        authorized=True,
    )
    assert "定向" in result
    con_mem = _memory_text(session, "con-1")
    pro_mem = _memory_text(session, "pro-1")
    assert "主持人：注意你的时间。" in con_mem
    assert "注意你的时间" not in pro_mem
    event = session.engine.events[-1]
    assert event.type == "host_message" and event.visibility == "role:con-1"


def test_directive_expiry(p10_client):
    """编排指示按行动、阶段、事件、手动撤销结束。"""
    game_id = _create_game(p10_client)
    session = _session(game_id)
    session.engine.start()
    session.engine.host_complete("开场主持")  # 进入第一阶段，便于测试阶段时效
    room_mod._tick_directives(session)  # 初始化行动计数锚点

    _call(
        session,
        "set_directive",
        {"text": "行动版", "expiry": "actions", "count": 1, "basis": "user"},
        authorized=True,
    )
    _call(
        session,
        "set_directive",
        {"text": "手动版", "expiry": "manual", "basis": "user"},
        authorized=True,
    )
    assert len(game_store.list_directives(game_id)) == 2
    session.engine._emit("speech", "pro-1", "public", {"text": "一句发言"})
    room_mod._tick_directives(session)
    left = game_store.list_directives(game_id)
    assert [d["text"] for d in left] == ["手动版"]

    # 阶段结束
    stage_id = session.engine.stage().id
    _call(
        session,
        "set_directive",
        {"text": "阶段版", "expiry": "stage", "basis": "user"},
        authorized=True,
    )
    assert game_store.list_directives(game_id)[-1]["expiryValue"] == stage_id
    session.engine.stage_index += 1  # 模拟进入下一阶段
    room_mod._tick_directives(session)
    assert [d["text"] for d in game_store.list_directives(game_id)] == ["手动版"]

    # 指定事件
    _call(
        session,
        "set_directive",
        {"text": "事件版", "expiry": "event", "event": "game_ended", "basis": "user"},
        authorized=True,
    )
    session.engine._emit("game_ended", "system", "public", {"reason": "test"})
    session.engine.status = "ended"
    room_mod._tick_directives(session)
    assert game_store.list_directives(game_id) == []


def test_ask_tool_confirm_and_approve(p10_client, monkeypatch):
    """指挥家提出的写入先生成卡片；同意后按原始参数执行。"""
    game_id = _create_game(p10_client)
    _install_fake_agent(
        monkeypatch,
        {
            "编排": [
                (
                    "set_directive",
                    {"text": "别抢话", "target": "pro-1", "expiry": "manual"},
                )
            ]
        },
        reply="需要你确认。",
    )
    with p10_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        _chat(ws, "加一条编排")
        _, works, pendings = _read_until_reply(ws)
        pending = next(p for p in pendings if p["kind"] == "tool_call")
        assert "依据：指挥家提出" in pending["summary"]
        assert game_store.list_directives(game_id) == []

        ws.send_text(
            json.dumps({"type": "resolve_pending", "pendingId": pending["id"], "approved": True})
        )
        work = _read_until_work(ws, "已执行")
        assert "编排指示" in work["text"]
        directives = game_store.list_directives(game_id)
        assert directives and directives[0]["text"] == "别抢话"
        assert directives[0]["target"] == "pro-1"


def test_reject_records_opinion_and_no_execution(p10_client, monkeypatch):
    """不同意：不执行，记录意见，意见进入下一轮上下文。"""
    game_id = _create_game(p10_client)
    _install_fake_agent(
        monkeypatch,
        {"编排": [("set_directive", {"text": "别抢话", "expiry": "manual"})]},
        reply="需要你确认。",
    )
    with p10_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        _chat(ws, "加一条编排")
        _, _, pendings = _read_until_reply(ws)
        pending = next(p for p in pendings if p["kind"] == "tool_call")
        ws.send_text(
            json.dumps(
                {
                    "type": "resolve_pending",
                    "pendingId": pending["id"],
                    "approved": False,
                    "note": "改成鼓励发言吧",
                }
            )
        )
        work = _read_until_work(ws, "用户不同意执行")
        assert "改成鼓励发言吧" in work["text"]
        assert game_store.list_directives(game_id) == []
        # 意见进入下一轮指挥家上下文（以用户反馈形式）
        history = room_mod._conductor_history(game_id)
        assert any("不同意" in h.content and "改成鼓励发言吧" in h.content for h in history)


def test_self_correction_cannot_bypass_authorization(p10_client, monkeypatch):
    """同一轮里反复调用写入工具仍逐次出卡片，自纠重试绕过不了授权。"""
    game_id = _create_game(p10_client)
    _install_fake_agent(
        monkeypatch,
        {
            "编排": [
                ("set_directive", {"text": "第一次", "expiry": "manual"}),
                ("set_directive", {"text": "第二次", "expiry": "manual"}),
            ]
        },
        reply="都要确认。",
    )
    with p10_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        _chat(ws, "加两条编排")
        _, _, pendings = _read_until_reply(ws)
        cards = [p for p in pendings if p["kind"] == "tool_call"]
        assert len(cards) == 2
        assert game_store.list_directives(game_id) == []


def test_no_keys_reachable(p10_client):
    """指挥家工具表与服务列表不暴露密钥。"""
    game_id = _create_game(p10_client)
    session = _session(game_id)
    tools, schemas = conductor_tools.build_conductor_tools(session, room_mod.hub)
    blob = json.dumps(schemas, ensure_ascii=False)
    assert "apiKey" not in blob and "api_key" not in blob
    for tool in tools.values():
        assert SECRET not in tool.description
    services = _call(session, "list_services", {}, authorized=True)
    assert "假生图" in services
    assert SECRET not in services


def test_image_tools_confirm_and_apply(p10_client, monkeypatch):
    """生图（F-18）：立绘只更新当前对局阵容、角色库不动；写回角色库走保存角色预设。"""
    calls: list[dict[str, Any]] = []

    async def fake_generate(record, prompt, *, size, transparent):
        calls.append({"prompt": prompt, "size": size, "transparent": transparent})
        return b"\x89PNG\r\n\x1a\nfake", {"model": "fake-image"}

    monkeypatch.setattr(conductor_tools, "_generate_image", fake_generate)
    char = library_store.list_characters()[0]
    game_id = _create_game(p10_client)
    session = _session(game_id)
    original_material = char["materialId"]
    _install_fake_agent(
        monkeypatch,
        {
            "画个形象": [
                (
                    "generate_character_portrait",
                    {"roleId": char["slot"], "prompt": "舞台灯光下的半身像", "basis": "user"},
                )
            ]
        },
        reply="已生成。",
    )
    with p10_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        _chat(ws, "给这个角色画个形象")
        _, _, pendings = _read_until_reply(ws)
        # 用户明确要求（basis=user）→ 直接生成，没有确认卡片
        assert not any(p["kind"] == "tool_call" for p in pendings)
        assert len(calls) == 1 and calls[0]["transparent"] is True
        saved = [
            m for m in material_store.list_materials() if m.get("prompt") == calls[0]["prompt"]
        ]
        assert saved and saved[-1]["kind"] == "portrait"
        # 对局阵容的立绘更新；角色库不变
        assert session.cast[char["slot"]]["portrait"] == saved[-1]["id"]
        assert library_store.get_character(char["id"])["materialId"] == original_material

    # 重启后对局仍使用生成的立绘（随阵容持久化）
    room_mod.hub.sessions.pop(game_id)
    restored = room_mod.hub.get_session(game_id)
    assert restored.cast[char["slot"]]["portrait"] == saved[-1]["id"]

    # 再走保存角色预设（总是确认）并同意后，角色库才更新
    result = _call(
        restored,
        "save_character_preset",
        {"roleId": char["slot"], "basis": "user"},
    )
    assert "确认卡片" in result
    assert library_store.get_character(char["id"])["materialId"] == original_material
    result2 = _call(
        restored,
        "save_character_preset",
        {"roleId": char["slot"]},
        authorized=True,
    )
    assert "已入库" in result2
    assert library_store.get_character(char["id"])["materialId"] == saved[-1]["id"]

    # 背景：用户明确要求 → 直接生成并应用
    session = _session(game_id)
    result = _call(
        session,
        "generate_background",
        {"prompt": "暖色木质小剧场", "basis": "user"},
        authorized=True,
    )
    assert "已生成" in result
    assert session.background_id.startswith("gen-")
    assert room_mod._snapshot_payload(session)["backgroundId"] == session.background_id


def test_end_pending_game_direct(p10_client, monkeypatch):
    """待开始的对局：指挥家可直接结束，不需要确认卡片。"""
    game_id = _create_game(p10_client)
    _install_fake_agent(
        monkeypatch,
        {"取消": [("end_game", {"reason": "不打了", "basis": "user"})]},
        reply="已结束。",
    )
    with p10_client.websocket_connect(f"/ws/room/{game_id}") as ws:
        ws.receive_text()
        _chat(ws, "这局取消吧")
        _, _, pendings = _read_until_reply(ws)
        assert not any(p["kind"] == "tool_call" for p in pendings)
        assert _session(game_id).engine.status == "ended"
