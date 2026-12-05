"""F-25：对局阵容是对局级数据——建局时固化，运行时与重启后都不再查角色库。"""

from __future__ import annotations

import copy
import json

import pytest
from fastapi.testclient import TestClient

from duet_langgraph.config import reset_config
from duet_langgraph.main import create_app
from duet_langgraph.store import games as game_store
from duet_langgraph.store import library as library_store
from duet_langgraph.store import providers as provider_store
from duet_langgraph.ws import room as room_mod


@pytest.fixture()
def cast_client(tmp_path, monkeypatch):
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
    with TestClient(create_app()) as client:
        yield client
    game_store.reset_for_test()
    reset_config()


def _preset_with_cast(cast: list[dict], preset_id: str, name: str) -> str:
    """以演示速战为骨架存一份自定义阵容的预设。"""
    base = next(p for p in library_store.list_presets() if p["id"] == "debate-4v4-demo")
    preset = copy.deepcopy(base)
    preset["id"] = preset_id
    preset["name"] = name
    by_slot = {c["slot"]: c["characterId"] for c in cast}
    preset["cast"] = [
        {"slot": item["slot"], "characterId": by_slot.get(item["slot"], item["characterId"])}
        for item in base["cast"]
    ]
    for item in cast:
        for entry in preset["cast"]:
            if entry["slot"] == item["slot"]:
                entry["characterId"] = item["characterId"]
    library_store.save_preset(preset)
    return preset_id


def _member(session, role_id: str) -> dict:
    return session.cast[role_id]


def test_preset_binding_fixed_into_cast(cast_client):
    """预设把角色甲放在反方一辩、角色乙放在反方二辩：建局后阵容来自甲与乙。"""
    preset_id = _preset_with_cast(
        [
            {"slot": "con-1", "characterId": "debater-pro-1"},
            {"slot": "con-2", "characterId": "debater-con-4"},
        ],
        "preset-f25-a",
        "F25 换阵容",
    )
    game_id = cast_client.post("/api/games", json={"presetId": preset_id}).json()["gameId"]
    session = room_mod.hub.get_session(game_id)

    char_a = library_store.get_character("debater-pro-1")
    char_b = library_store.get_character("debater-con-4")
    con1 = _member(session, "con-1")
    con2 = _member(session, "con-2")
    assert con1["characterId"] == "debater-pro-1"
    assert con1["personaName"] == char_a["name"]
    assert con1["style"] == char_a["style"]
    assert con1["voices"] == char_a["voices"]
    assert con1["portrait"] == char_a["materialId"]
    assert not con1["temporary"]
    assert con2["characterId"] == "debater-con-4"
    assert con2["voices"] == char_b["voices"]

    # 快照与详情接口带得出阵容（人设名）
    detail = cast_client.get(f"/api/games/{game_id}").json()
    cast = {c["roleId"]: c for c in detail["cast"]}
    assert cast["con-1"]["personaName"] == char_a["name"]


def test_library_change_does_not_affect_running_or_ended_game(cast_client):
    """建局后修改角色库：进行中与已结束的对局风格、音色、立绘都不变。"""
    preset_id = _preset_with_cast([], "preset-f25-b", "F25 不漂移")
    game_id = cast_client.post("/api/games", json={"presetId": preset_id}).json()["gameId"]
    session = room_mod.hub.get_session(game_id)
    before = copy.deepcopy(session.cast["pro-1"])

    char = library_store.get_character("debater-pro-1")
    char["style"] = "改过的风格"
    char["voices"] = {"3.0": "changed-v3", "2.0": "changed-v2"}
    char["materialId"] = "changed-portrait"
    library_store.save_character(char)

    assert session.cast["pro-1"] == before
    payload = cast_client.get(f"/api/games/{game_id}").json()
    assert payload["castMaterials"]["pro-1"] == before["portrait"]

    # 已结束的对局同样不变（只读）：结束并落库后，归档详情仍取建局时的阵容
    session.engine.end("user_request")
    session.persist()
    room_mod.hub.sessions.pop(game_id)
    detail = cast_client.get(f"/api/games/{game_id}").json()
    assert detail["status"] == "ended"
    cast = {c["roleId"]: c for c in detail["cast"]}
    assert cast["pro-1"]["style"] == before["style"]
    assert cast["pro-1"]["voices"] == before["voices"]
    assert cast["pro-1"]["portrait"] == before["portrait"]


def test_cast_survives_restart(cast_client):
    """重启后阵容恢复一致（含临时角色）。"""
    preset_id = _preset_with_cast([], "preset-f25-c", "F25 重启")
    game_id = cast_client.post("/api/games", json={"presetId": preset_id}).json()["gameId"]
    session = room_mod.hub.get_session(game_id)
    before = copy.deepcopy(session.cast)

    room_mod.hub.sessions.pop(game_id)  # 模拟服务重启：内存会话清掉
    restored = room_mod.hub.get_session(game_id)
    assert restored.cast == before

    # 临时角色也随阵容持久化
    rules = json.loads(session.rules_json)
    temp = [
        {
            "slot": "con-1",
            "id": "char-temp-1",
            "name": "临时辩手",
            "style": "即兴发挥",
            "voices": {"3.0": "temp-v3", "2.0": "temp-v2"},
            "materialId": "portrait-fan1",
        }
    ]
    game_id2 = room_mod.hub.create_game_from_rules(rules, name="带临时角色", temp_characters=temp)
    room_mod.hub.sessions.pop(game_id2)
    restored2 = room_mod.hub.get_session(game_id2)
    assert restored2.cast["con-1"]["temporary"] is True
    assert restored2.cast["con-1"]["personaName"] == "临时辩手"


def test_unbound_slot_falls_back_to_builtin(cast_client):
    """预设没绑定（或绑定的角色已不在库）：回落该槽位内置角色。"""
    # 预设里 con-1 指向一个已被删除的角色编号
    preset_id = _preset_with_cast(
        [{"slot": "con-1", "characterId": "char-deleted-404"}],
        "preset-f25-d",
        "F25 回落",
    )
    game_id = cast_client.post("/api/games", json={"presetId": preset_id}).json()["gameId"]
    session = room_mod.hub.get_session(game_id)

    from duet_langgraph.store.library_data import DEFAULT_DEBATERS

    builtin = {c["slot"]: c for c in DEFAULT_DEBATERS}
    con1 = _member(session, "con-1")
    assert con1["characterId"] == builtin["con-1"]["id"]
    assert con1["voices"] == builtin["con-1"]["voices"]
    # 其他槽位照常来自角色库
    assert _member(session, "pro-1")["characterId"] == "debater-pro-1"


def test_temp_character_overrides_slot(cast_client):
    """临时角色覆盖槽位后，原角色在该对局里不再出现。"""
    preset_id = _preset_with_cast([], "preset-f25-e", "F25 临时覆盖")
    game_id = cast_client.post("/api/games", json={"presetId": preset_id}).json()["gameId"]
    session = room_mod.hub.get_session(game_id)
    rules = json.loads(session.rules_json)
    temp = [
        {
            "slot": "con-1",
            "id": "char-temp-2",
            "name": "临时角色",
            "style": "临时风格",
            "voices": {"3.0": "temp2-v3", "2.0": "temp2-v2"},
            "materialId": "portrait-fan2",
        }
    ]
    new_id = room_mod.hub.create_game_from_rules(rules, name="覆盖对局", temp_characters=temp)
    new_session = room_mod.hub.get_session(new_id)
    con1 = _member(new_session, "con-1")
    assert con1["temporary"] is True
    assert con1["characterId"] == "char-temp-2"
    assert con1["voices"] == {"3.0": "temp2-v3", "2.0": "temp2-v2"}
    # 原角色（debater-con-1 江暖）不再出现在这场对局的阵容里
    ids = {m["characterId"] for m in new_session.cast.values()}
    assert "debater-con-1" not in ids
