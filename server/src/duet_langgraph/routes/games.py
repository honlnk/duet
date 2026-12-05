"""对局路由（计划 11.1）：列表、详情（事件）、删除（仅已结束）、再来一局、
从玩法预设创建待开始对局；角色库/玩法预设只读；指挥家工作对话历史。
对局控制类操作走房间通道，不在 HTTP。"""

from __future__ import annotations

import json

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ..engine.model import parse_rule_package
from ..store import games as game_store
from ..store import library as library_store
from ..ws.room import hub, role_perspective, snapshot_for_route

router = APIRouter()


def _statistics_from_events(rules, events: list[dict]) -> dict:
    """归档对局的发言统计（与引擎 statistics 同口径）。"""
    per_role: dict[str, dict] = {
        r.id: {"name": r.name, "count": 0, "chars": 0, "seconds": 0.0} for r in rules.roles
    }
    for e in events:
        if e.get("type") != "speech":
            continue
        entry = per_role.get(e.get("source"))
        if entry is None:
            continue
        entry["count"] += 1
        entry["chars"] += int(e.get("payload", {}).get("chars", 0))
        entry["seconds"] += float(e.get("payload", {}).get("costSec", 0.0))
    by_faction: dict[str, dict] = {}
    for r in rules.roles:
        agg = by_faction.setdefault(r.faction, {"count": 0, "chars": 0, "seconds": 0.0})
        entry = per_role[r.id]
        agg["count"] += entry["count"]
        agg["chars"] += entry["chars"]
        agg["seconds"] = round(agg["seconds"] + entry["seconds"], 2)
    return {"roles": per_role, "factions": by_faction}


def _archived_detail(row: dict, events: list[dict]) -> dict:
    """已结束/重启后可读的详情：规则、快照、事件与统计（计划 11.3）。"""
    rules = parse_rule_package(json.loads(row["rules_json"]))
    snap = json.loads(row["snapshot_json"])
    stage_index = int(snap.get("stage_index") or 0)
    stage = rules.stages[stage_index] if 0 <= stage_index < len(rules.stages) else None
    return {
        "gameId": row["id"],
        "name": row["name"],
        "status": row["status"],
        "pauseReason": row["pause_reason"],
        "winner": row["winner"],
        "presetName": row["preset"],
        "topic": snap.get("topic") or "",
        "stage": {"id": stage.id, "name": stage.name} if stage else None,
        "factions": [{"id": f.id, "name": f.name} for f in rules.factions],
        "roles": [
            {"id": r.id, "name": r.name, "faction": r.faction, "duty": r.duty} for r in rules.roles
        ],
        "quota": snap.get("quota") or {},
        "control": snap.get("control") or {},
        "actor": snap.get("actor"),
        "verdict": snap.get("verdict"),
        "cast": snap.get("cast") or [],
        "directives": game_store.list_directives(row["id"], status=None),
        "statistics": _statistics_from_events(rules, events),
        "events": events,
        "pending": game_store.list_open_pendings(row["id"]),
    }


@router.get("/api/library/characters")
async def list_characters() -> dict:
    return {"characters": library_store.list_characters()}


@router.get("/api/library/presets")
async def list_presets() -> dict:
    return {"presets": library_store.list_presets()}


@router.get("/api/library/presets/{preset_id}")
async def get_preset(preset_id: str):
    preset = library_store.get_preset(preset_id)
    if preset is None:
        return JSONResponse({"error": "玩法预设不存在"}, status_code=404)
    return {"preset": preset}


@router.post("/api/games")
async def create_game(body: dict) -> dict:
    """从玩法预设创建待开始对局（并切为当前对局）。"""
    preset_id = str(body.get("presetId", ""))
    try:
        game_id = hub.create_game(preset_id)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=404)
    return {"gameId": game_id}


@router.get("/api/games")
async def list_games() -> dict:
    # 只显示游戏名称（计划 12）；带状态供列表分组
    items = [
        {
            "id": g["id"],
            "name": g["name"],
            "status": g["status"],
            "winner": g["winner"],
            "current": bool(g["current"]),
            "createdAt": g["created_at"],
            "updatedAt": g["updated_at"],
        }
        for g in game_store.list_games()
    ]
    return {"games": items}


@router.get("/api/games/{game_id}")
async def game_detail(game_id: str):
    row = game_store.load_game(game_id)
    if row is None:
        return JSONResponse({"error": "对局不存在"}, status_code=404)
    session = hub.get_session(game_id)
    if session is not None:
        # 活跃会话：取实时快照
        return snapshot_for_route(session)
    events = game_store.load_events(game_id)
    return _archived_detail(row, events)


@router.get("/api/games/{game_id}/roles/{role_id}")
async def game_role_view(game_id: str, role_id: str):
    """角色可见视角：该角色记得的消息、关键事实与压缩摘要（计划 11.3）。"""
    payload = role_perspective(game_id, role_id)
    if payload is None:
        return JSONResponse({"error": "对局或角色不存在"}, status_code=404)
    return payload


@router.delete("/api/games/{game_id}")
async def delete_game(game_id: str) -> dict:
    ok, reason = game_store.delete_game(game_id)
    if not ok:
        return JSONResponse({"error": reason}, status_code=400)
    hub.sessions.pop(game_id, None)
    return {"ok": True}


@router.post("/api/games/{game_id}/rematch")
async def rematch(game_id: str) -> dict:
    try:
        new_id = hub.rematch(game_id)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return {"gameId": new_id}


@router.get("/api/conductor/chats")
async def conductor_chats(game_id: str | None = None) -> dict:
    return {"chats": game_store.load_conductor_chats(game_id)}
