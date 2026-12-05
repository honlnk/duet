"""对局路由（计划 11.1）：列表、详情（事件）、删除（仅已结束）、再来一局、
从玩法预设创建待开始对局；角色库/玩法预设只读；指挥家工作对话历史。
对局控制类操作走房间通道，不在 HTTP。"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ..store import games as game_store
from ..store import library as library_store
from ..ws.room import hub, snapshot_for_route

router = APIRouter()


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
    return {
        "gameId": game_id,
        "status": row["status"],
        "pauseReason": row["pause_reason"],
        "winner": row["winner"],
        "presetName": row["preset"],
        "events": events,
        "pending": game_store.list_open_pendings(game_id),
    }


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
        return JSONResponse({"error": str(e)}, status_code=404)
    return {"gameId": new_id}


@router.get("/api/conductor/chats")
async def conductor_chats(game_id: str | None = None) -> dict:
    return {"chats": game_store.load_conductor_chats(game_id)}
