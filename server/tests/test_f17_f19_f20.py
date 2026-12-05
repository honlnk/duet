"""④ F-17 / F-19 / F-20：指挥家角色工具、十项工具补齐与玩法预设。

- F-17：临时角色只进本局阵容（直接执行，角色库不动）；保存角色预设总是确认；
  修改/删除角色预设须用户要求；删除被预设引用的角色后建局回落内置角色；
- F-18 见 test_p10_conductor.py::test_image_tools_confirm_and_apply（立绘只进本局）；
- F-19：重试失败行动、跳过行动、切换阶段、提出裁决、宣布结果、读取对局带余额、
  列出角色不截断；指挥家自行提出的写入路径全部经过授权闸门；
- F-20：保存预设取当前对局的阵容/背景/辩题；含临时角色拒绝；修改/删除预设
  不影响已建对局。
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
def f17_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    reset_config()
    game_store.reset_for_test()
    provider_store.add_connection(
        "text",
        {"name": "假文字", "baseUrl": "https://fake.llm/v1", "apiKey": "sk", "model": "m"},
    )
    provider_store.add_connection(
        "image",
        {"name": "假生图", "baseUrl": "https://fake.image/v1", "apiKey": "sk-img", "model": "img"},
    )

    def scripted_llm():
        async def call(messages, temperature, max_tokens, thinking="off"):
            system = messages[0]["content"] if messages else ""
            if "主持人" in system:
                return "（主持词）感谢各位观众。", {"input_tokens": 10}
            return "辩手观点陈述。我们主张稳步推进，兼顾当下与长远。" * 2, {"input_tokens": 20}

        return call

    monkeypatch.setattr(room_mod, "_default_llm", scripted_llm)
    monkeypatch.setattr(room_mod, "VIEWER_LOST_TIMEOUT_S", 60)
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


def _tools(session, authorized: bool = False):
    tools, _schemas = conductor_tools.build_conductor_tools(
        session, session.hub, authorized=authorized
    )
    return tools


def _call(session, name: str, args: dict[str, Any], *, authorized: bool = False) -> str:
    tool = _tools(session, authorized=authorized)[name]
    return asyncio.run(tool.run(tool.args_schema(**args)))


def _game(client: TestClient, preset_id: str = "debate-4v4-demo") -> str:
    resp = client.post("/api/games", json={"presetId": preset_id})
    return resp.json()["gameId"]


def _session(game_id: str):
    return room_mod.hub.get_session(game_id)


def _drive_to_free(engine) -> None:
    engine.start()
    engine.host_complete("开场。")
    engine.submit_speech("正立论。" + "字" * 60)
    engine.submit_speech("反立论。" + "字" * 60)
    engine.host_complete("进入攻辩。")
    for text in ("攻1", "攻2", "攻3", "攻4"):
        engine.submit_speech(text)
    engine.host_complete("进入自由辩论。")


# ============================= F-17 =============================


def test_f17_temp_character_direct_no_library_write(f17_client):
    """指挥家自行提出创建临时角色：直接执行、只进本局阵容、角色库不变。"""
    game_id = _game(f17_client)
    session = _session(game_id)
    before = copy.deepcopy(library_store.list_characters())

    result = _call(
        session,
        "create_temp_character",
        {
            "name": "临时辩手小七",
            "style": "语速飞快，爱抬杠",
            "faction": "con",
            "basis": "conductor",
        },
    )
    assert "已加入本局阵容" in result
    member = session.cast["con-1"]
    assert member["temporary"] is True
    assert member["personaName"] == "临时辩手小七"
    # 初始配置：音色/立绘沿用槽位内置角色（不再全员一个默认音色）
    from duet_langgraph.store.library_data import DEFAULT_DEBATERS

    builtin = next(c for c in DEFAULT_DEBATERS if c["slot"] == "con-1")
    assert member["voices"] == builtin["voices"]
    assert member["portrait"] == builtin["materialId"]
    # 角色库文件内容不变
    assert library_store.list_characters() == before


def test_f17_save_character_preset_needs_card(f17_client):
    """保存角色预设：出确认卡片；同意后入库；不同意不入库。"""
    game_id = _game(f17_client)
    session = _session(game_id)

    result = _call(
        session,
        "save_character_preset",
        {"roleId": "pro-2", "basis": "conductor"},
    )
    assert "确认卡片" in result
    names = [c.get("name") for c in library_store.list_characters()]
    assert "陆云舟" in names  # 原本就在库；确认没有新增条目
    assert len(library_store.list_characters()) == 8

    # 同意 → 授权重放入库（以临时角色来源验证：新建一条）
    session.cast["con-1"] = {
        "roleId": "con-1",
        "characterId": "temp-xyz",
        "personaName": "入库候选",
        "publicDuty": "测试定位",
        "style": "测试风格",
        "voices": {"3.0": "v3", "2.0": "v2"},
        "portrait": "portrait-fan1",
        "connectionId": "",
        "temporary": True,
    }
    result2 = _call(session, "save_character_preset", {"roleId": "con-1"}, authorized=True)
    assert "已入库" in result2
    saved = library_store.get_character("temp-xyz")
    assert saved is not None and saved["name"] == "入库候选"


def test_f17_update_delete_preset_auth_gates(f17_client):
    """修改/删除角色预设：用户要求直接执行；指挥家提出出卡片。"""
    char_id = "debater-pro-3"
    session = _session(_game(f17_client))

    result = _call(
        session,
        "update_character_preset",
        {"characterId": char_id, "style": "改成的新风格", "basis": "user"},
    )
    assert "已修改" in result
    assert library_store.get_character(char_id)["style"] == "改成的新风格"

    result2 = _call(
        session,
        "update_character_preset",
        {"characterId": char_id, "style": "指挥家擅自改", "basis": "conductor"},
    )
    assert "确认卡片" in result2
    assert library_store.get_character(char_id)["style"] == "改成的新风格"

    result3 = _call(
        session,
        "delete_character_preset",
        {"characterId": char_id, "basis": "user"},
    )
    assert "已删除" in result3
    assert library_store.get_character(char_id) is None

    library_store.save_character({"id": char_id, "slot": "pro-3", "name": "苏淑宁"})
    result4 = _call(
        session,
        "delete_character_preset",
        {"characterId": char_id, "basis": "conductor"},
    )
    assert "确认卡片" in result4
    assert library_store.get_character(char_id) is not None


def test_f17_delete_referenced_slot_falls_back_to_builtin(f17_client):
    """删除被预设引用的角色：用该预设建局成功，槽位回落内置角色。"""
    from duet_langgraph.store.library_data import DEFAULT_DEBATERS

    builtin_con1 = next(c for c in DEFAULT_DEBATERS if c["slot"] == "con-1")
    assert library_store.delete_character("debater-con-1")
    preset = library_store.get_preset("debate-4v4-demo")
    game_id = room_mod.hub.create_game(preset["id"])
    session = _session(game_id)
    member = session.cast["con-1"]
    assert member["characterId"] == builtin_con1["id"]  # 回落内置角色
    assert member["personaName"] == builtin_con1["name"]


def test_f17_temp_character_speech_portrait_and_restart(f17_client, monkeypatch):
    """临时角色接管、发言、生成立绘正常；重启后仍随阵容持久化。"""
    calls: list[dict[str, Any]] = []

    async def fake_generate(record, prompt, *, size, transparent):
        calls.append({"prompt": prompt})
        return b"\x89PNG fake", {"model": "fake-image"}

    monkeypatch.setattr(conductor_tools, "_generate_image", fake_generate)
    game_id = _game(f17_client)
    session = _session(game_id)
    engine = session.engine

    result = _call(
        session,
        "create_temp_character",
        {"name": "临时小七", "style": "抬杠选手", "slot": "con-1", "basis": "user"},
    )
    assert "已加入" in result

    async def scenario():
        engine.start()
        await room_mod._run_hosting(session, "opening")
        engine.submit_speech("正立论。" + "字" * 60)
        engine.take_over("con-1")  # 接管临时角色
        session.staged = None
        session.displaying = None
        await room_mod._cmd_submit_speech(session, {"text": "临时角色发言测试。"})
        assert any(e.type == "speech" and e.source == "con-1" for e in engine.events)
        # 生成立绘 → 只更新本局阵容（用户明确要求，直接执行）
        result = await _acall(
            session, "generate_character_portrait", {"roleId": "con-1", "basis": "user"}
        )
        assert "已生成" in result

    async def _acall(sess, name, args):
        tool = _tools(sess)[name]
        return await tool.run(tool.args_schema(**args))

    asyncio.run(scenario())
    assert calls and session.cast["con-1"]["portrait"].startswith("gen-")

    session.persist()
    room_mod.hub.sessions.pop(game_id)
    restored = _session(game_id)
    member = restored.cast["con-1"]
    assert member["temporary"] is True
    assert member["personaName"] == "临时小七"
    assert member["portrait"].startswith("gen-")


async def _acall_helper(session, name, args):
    tool = _tools(session)[name]
    return await tool.run(tool.args_schema(**args))


# ============================= F-19 =============================


def test_f19_retry_failed_action(f17_client):
    """生成出错暂停后重试：对局恢复、当前行动者不变、重新生成。"""
    game_id = _game(f17_client)
    session = _session(game_id)
    engine = session.engine
    engine.start()
    engine.host_complete("开场。")
    assert engine.current_actor() == "pro-1"
    engine.pause("error")

    async def scenario():
        result = await _acall_helper(session, "retry_failed_action", {"basis": "user"})
        assert "重新生成" in result
        assert engine.status == "running"
        assert engine.current_actor() == "pro-1"  # 行动者不变
        deadline = asyncio.get_event_loop().time() + 2
        while asyncio.get_event_loop().time() < deadline and session.staged is None:
            await asyncio.sleep(0.02)
        assert session.staged is not None and session.staged["role_id"] == "pro-1"

    asyncio.run(scenario())


def test_f19_retry_rejected_for_other_pause(f17_client):
    """其他原因暂停时重试：拒绝，事件流不变。"""
    game_id = _game(f17_client)
    session = _session(game_id)
    engine = session.engine
    engine.start()
    engine.pause("user")
    seq_before = engine.events[-1].seq
    result = _call(session, "retry_failed_action", {"basis": "user"})
    assert "不是生成出错" in result
    assert engine.status == "paused"
    assert [e.seq for e in engine.events if e.seq > seq_before] == []


def test_f19_skip_action_flow(f17_client):
    """跳过行动：speech_skipped → next_assigned，额度不变；恰好完成时等主持。"""
    game_id = _game(f17_client)
    session = _session(game_id)
    engine = session.engine
    _drive_to_free(engine)
    quota_before = copy.deepcopy(engine.quota)
    seq_before = engine.events[-1].seq

    async def scenario():
        result = await _acall_helper(
            session, "skip_current_action", {"reason": "设备故障", "basis": "user"}
        )
        assert "行动权已流转" in result
        types = [e.type for e in engine.events if e.seq > seq_before]
        assert types[0] == "speech_skipped"
        assert types[1] == "next_assigned"  # 自由辩论：行动权照常流转
        assert engine.quota == quota_before  # 不扣额度

    asyncio.run(scenario())

    # 双方额度压到最小有效字数以下：跳过恰好让阶段完成 → 等待主持
    engine.quota["team:pro"] = 1.0
    engine.quota["team:con"] = 1.0

    async def finish():
        result = await _acall_helper(session, "skip_current_action", {"basis": "user"})
        # 跳过恰好让阶段完成：工具在主持过渡推进前取状态，如实报告等待主持
        assert "等待主持" in result
        assert engine.stage().id == "summary"  # 自由辩论已收尾，进入总结陈词

    asyncio.run(finish())


def test_f19_skip_verdict_stage_rejected(f17_client):
    """裁决阶段不能跳过。"""
    game_id = _game(f17_client)
    session = _session(game_id)
    engine = session.engine
    engine.start()
    engine.host_complete("开场。")
    engine.force_switch_stage(4, reason="直达裁决")
    result = _call(session, "skip_current_action", {"basis": "user"})
    assert "裁决阶段不能跳过" in result


def test_f19_switch_stage_modes(f17_client):
    """切换阶段：等待主持时正常切换直接执行；提前须用户要求；回退拒绝。"""
    game_id = _game(f17_client)
    session = _session(game_id)
    engine = session.engine
    engine.start()

    # 未完成时提前切换：指挥家自行提出 → 卡片
    result = _call(
        session,
        "switch_stage",
        {"targetStageId": "free", "reason": "时间不够", "basis": "conductor"},
    )
    assert "确认卡片" in result
    assert engine.stage_index == -1

    # 用户要求 → 直接提前切换（跳过 opening/cross），原因写入事件流
    seq_before = len(engine.events)
    result2 = _call(
        session,
        "switch_stage",
        {"targetStageId": "free", "reason": "时间不够", "basis": "user"},
    )
    assert "已切换" in result2
    event = engine.events[-1]
    assert event.type == "stage_entered"
    assert event.seq > seq_before
    assert "时间不够" in event.payload.get("reason", "")
    assert event.payload.get("skippedStages") == ["opening", "cross"]

    # 回退被拒绝
    result3 = _call(
        session,
        "switch_stage",
        {"targetStageId": "opening", "reason": "重来", "basis": "user"},
    )
    assert "不能回退" in result3

    # 跳过多阶段：中间阶段记入载荷
    result4 = _call(
        session,
        "switch_stage",
        {"targetStageId": "verdict", "reason": "直接裁决", "basis": "user"},
    )
    assert "跳过了" in result4
    entered = [e for e in engine.events if e.type == "stage_entered"][-1]
    assert entered.payload.get("skippedStages") == ["summary"]

    # 重新开一局验证正常切换（等待主持时直接执行，无需卡片）
    game_id2 = _game(f17_client)
    session2 = _session(game_id2)
    engine2 = session2.engine
    engine2.start()
    engine2.host_complete("开场。")

    async def normal_switch():
        engine2.submit_speech("正立。" + "字" * 60)
        engine2.submit_speech("反立。" + "字" * 60)
        assert engine2.waiting_hosting is True
        result = await _acall_helper(session2, "switch_stage", {})
        assert "主持过渡完成" in result
        assert engine2.stage().id == "cross"

    asyncio.run(normal_switch())


def test_f19_propose_and_declare_verdict(f17_client):
    """提出裁决：只在裁决阶段、只生成卡片、状态不变；宣布结果须同意记录。"""
    game_id = _game(f17_client)
    session = _session(game_id)
    engine = session.engine
    engine.start()
    engine.host_complete("开场。")

    # 非裁决阶段拒绝
    result = _call(session, "propose_verdict", {"winner": "pro", "reason": "更完整"})
    assert "只有裁决阶段" in result

    # 直达裁决阶段
    engine.force_switch_stage(4, reason="测试")
    assert engine.stage().action.kind == "conductor"
    result2 = _call(session, "propose_verdict", {"winner": "pro", "reason": "正方立论更完整"})
    assert "待确认卡片" in result2
    assert engine.verdict.status == "proposed"
    assert engine.status == "running"  # 只生成卡片，对局状态不变

    open_cards = game_store.list_open_pendings(game_id)
    assert any(p["kind"] == "verdict" for p in open_cards)

    # 未同意不能宣布
    result3 = _call(session, "declare_result", {})
    assert "没有经用户同意" in result3
    assert engine.status == "running"  # 宣布前对局不结束

    # 同意后宣布并结束（共用房间宣布逻辑）
    engine.resolve_verdict(True)

    async def declare():
        result = await _acall_helper(session, "declare_result", {})
        assert "已宣布结果" in result
        assert engine.status == "ended"
        assert engine.winner == "pro"

    asyncio.run(declare())


def test_f19_get_game_quota_and_full_style(f17_client):
    """读取对局返回每个角色余额；列出角色不截断长风格。"""
    game_id = _game(f17_client)
    session = _session(game_id)
    engine = session.engine
    engine.start()
    engine.host_complete("开场。")
    engine.submit_speech("正立。" + "字" * 100)

    result = _call(session, "get_game", {})
    assert "剩余" in result and "pro-1" in result
    assert f"{engine.quota['pro-1']:.0f}" in result

    # 超过 50 字的风格不截断
    long_style = "很" * 80
    library_store.update_character("debater-con-2", {"style": long_style})
    listing = _call(session, "list_characters", {})
    assert long_style in listing


def test_f19_in_game_scope_gate(f17_client):
    """局内工具在对局结束后拒绝（适用范围闸门）。"""
    game_id = _game(f17_client)
    session = _session(game_id)
    engine = session.engine
    engine.start()
    engine.end("user_request")
    for name, args in (
        ("create_temp_character", {"name": "临时", "style": "风格", "basis": "user"}),
        ("set_role_model", {"roleId": "pro-1", "connectionId": "conn-x", "basis": "user"}),
        ("retry_failed_action", {"basis": "user"}),
        ("skip_current_action", {"basis": "user"}),
        ("switch_stage", {"targetStageId": "free", "basis": "user"}),
    ):
        result = _call(session, name, args)
        assert "只在局内可用" in result, f"{name} 应被范围闸门拒绝"


def test_f19_write_tools_all_go_through_gate(f17_client):
    """新写入工具的「指挥家自行提出」路径都经过授权闸门（出卡片，不执行）。"""
    game_id = _game(f17_client)
    session = _session(game_id)
    engine = session.engine
    engine.start()
    engine.host_complete("开场。")
    quota_before = copy.deepcopy(engine.quota)
    seq_before = engine.events[-1].seq

    # skip_current_action / retry（非出错暂停）/ switch（提前）都出卡片且不执行
    r1 = _call(session, "skip_current_action", {"reason": "x", "basis": "conductor"})
    assert "确认卡片" in r1
    assert engine.quota == quota_before
    r2 = _call(session, "switch_stage", {"targetStageId": "free", "basis": "conductor"})
    assert "确认卡片" in r2
    assert engine.stage().id == "opening"
    r3 = _call(session, "retry_failed_action", {"basis": "conductor"})
    assert "没有失败的行动可重试" in r3  # precheck 直接拒绝（非出错暂停）
    r4 = _call(session, "propose_verdict", {"winner": "pro", "reason": "x"})
    assert "只有裁决阶段" in r4  # precheck 拒绝
    assert [e.seq for e in engine.events if e.seq > seq_before] == []


# ============================= F-20 =============================


def _small_package() -> dict[str, Any]:
    """四角色迷你规则包（验证保存预设取对局阵容而非角色库全量）。"""
    return {
        "formatVersion": "duet-rules-v1",
        "game": {"id": "mini-debate", "name": "迷你辩论"},
        "speechDefaults": {
            "quotaOwner": "person",
            "seconds": 30,
            "charsPerMinute": 240,
            "lowQuotaRemindSec": 10,
            "minEffectiveChars": 5,
        },
        "factions": [
            {"id": "pro", "name": "正方"},
            {"id": "con", "name": "反方"},
        ],
        "roles": [
            {"id": "pro-1", "name": "正一", "faction": "pro", "duty": "立论"},
            {"id": "pro-2", "name": "正二", "faction": "pro", "duty": "总结"},
            {"id": "con-1", "name": "反一", "faction": "con", "duty": "立论"},
            {"id": "con-2", "name": "反二", "faction": "con", "duty": "总结"},
        ],
        "stages": [
            {
                "id": "opening",
                "name": "立论",
                "action": {
                    "kind": "sequence",
                    "actors": ["pro-1", "con-1"],
                    "speech": {"quotaOwner": "person", "seconds": 30},
                },
                "completion": {"all": [{"fact": "completedActions", "op": "ge", "value": 2}]},
            },
            {
                "id": "verdict",
                "name": "裁决",
                "action": {"kind": "conductor"},
                "completion": {"all": [{"fact": "verdictConfirmed", "op": "eq", "value": True}]},
            },
        ],
    }


def test_f20_save_preset_from_current_game(f17_client):
    """当前对局用 4 个角色、一张指定背景：保存的预设阵容是这 4 个、背景是这张。"""
    package = _small_package()
    game_id = room_mod.hub.create_game_from_rules(package, name="迷你", topic="先效率还是先风险")
    session = _session(game_id)
    assert len(session.cast) == 4

    result = _call(
        session,
        "save_preset",
        {
            "name": "迷你预设",
            "rulesPackage": package,
            "basis": "user",
        },
        authorized=True,
    )
    assert "已保存" in result
    preset = next(p for p in library_store.list_presets() if p["name"] == "迷你预设")
    assert len(preset["cast"]) == 4
    saved_ids = {c["characterId"] for c in preset["cast"]}
    assert saved_ids == {m["characterId"] for m in session.cast.values()}
    assert preset["topic"] == "先效率还是先风险"
    assert preset["scene"]["backgroundId"] == session.background_id


def test_f20_save_preset_rejects_temp_cast(f17_client):
    """阵容含临时角色：拒绝并提示先保存角色预设。"""
    package = _small_package()
    game_id = room_mod.hub.create_game_from_rules(package, name="迷你2")
    session = _session(game_id)
    member = session.cast["pro-1"]
    member["temporary"] = True

    result = _call(
        session,
        "save_preset",
        {"name": "带临时", "rulesPackage": package, "basis": "user"},
        authorized=True,
    )
    assert "临时角色" in result and "save_character_preset" in result
    assert not any(p["name"] == "带临时" for p in library_store.list_presets())


def test_f20_save_preset_without_game_requires_cast(f17_client):
    """没有当前对局：不传阵容报错；显式传阵容则保存。"""
    package = _small_package()
    game_id = _game(f17_client)  # demo 预设（不是 mini 包）
    session = _session(game_id)
    session.engine.end("user_request")  # 结束后视为没有当前对局

    result = _call(
        session,
        "save_preset",
        {"name": "无阵容", "rulesPackage": package, "basis": "user"},
        authorized=True,
    )
    assert "必须显式传入阵容" in result

    result2 = _call(
        session,
        "save_preset",
        {
            "name": "有阵容",
            "rulesPackage": package,
            "cast": [
                {"slot": "pro-1", "characterId": "debater-pro-1"},
                {"slot": "con-1", "characterId": "debater-con-1"},
            ],
            "basis": "user",
        },
        authorized=True,
    )
    assert "已保存" in result2
    preset = next(p for p in library_store.list_presets() if p["name"] == "有阵容")
    assert len(preset["cast"]) == 2


def test_f20_update_delete_preset_keeps_old_games(f17_client):
    """修改预设后此前建的对局阵容不变；删除预设后对局照常打开。"""
    preset_id = "debate-4v4-demo"
    game_id = _game(f17_client, preset_id)
    session = _session(game_id)
    cast_before = copy.deepcopy(session.cast)

    changes = {
        "presetId": preset_id,
        "name": "演示速战（改）",
        "cast": [{"slot": "pro-1", "characterId": "debater-con-4"}],
    }
    result = _call(session, "update_preset", {**changes, "basis": "user"})
    assert "已修改" in result
    assert session.cast == cast_before  # 已建对局阵容不变

    result2 = _call(session, "delete_preset", {"presetId": preset_id, "basis": "user"})
    assert "已删除" in result2
    room_mod.hub.sessions.pop(game_id)
    reopened = _session(game_id)  # 删除预设后对局照常打开
    assert reopened.cast["pro-1"]["characterId"] == cast_before["pro-1"]["characterId"]
