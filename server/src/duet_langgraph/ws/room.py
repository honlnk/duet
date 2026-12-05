"""房间服务（计划 5.2 / 11.2，阶段 5）：对局流水线 + WebSocket 房间通道。

- 单一 WebSocket 通道：控制、展示信号、指挥家事件全部走这里（T-5）。
- 流水线：AI 生成 → 截断暂存（最多一条）→ 展示开始时提交（扣额度/事件/记忆）
  → 展示期间预生成下一位（只预生成一条，不抢占）。
- 断线：15 秒没有展示信号自动暂停（原因 viewer_lost）；回来发 join 拿快照续播。
- 服务重启：running 对局由 games 库恢复为暂停；暂存丢弃；从句边界续播不重复扣额度。
- 主持回合：开场/阶段完成时触发指挥家回合（同一循环骨架 + 主持工具子集），
  失败重试一次，仍失败走模板公告；裁决阶段自动触发指挥家提案 → 待确认卡片。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import uuid
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from ..ai import speaker
from ..ai import voices as voices_lib
from ..ai.speaker import SpeechError
from ..engine.core import EngineError, GameEngine, GameEvent, truncate_to_quota
from ..memory.store import MemoryStore
from ..store import games as game_store
from ..store import library as library_store
from ..store import materials as material_store
from ..store import providers as provider_store

logger = logging.getLogger(__name__)

VIEWER_LOST_TIMEOUT_S = 15.0


def default_provider() -> dict[str, Any] | None:
    """指挥家与辩手默认使用默认文字连接（Q-14 / 13.1）。"""
    try:
        provider = provider_store.get_default_provider()
        return provider.model_dump() if provider else None
    except Exception:  # noqa: BLE001
        return None


# ----------------------------- LLM 调用（openai 兼容最小实现） -----------------------------


async def _post_chat(
    provider: dict[str, Any],
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
    thinking: str | None = None,
    tools: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """openai 兼容最小调用，返回 (assistant message, usage)。

    思考模型（如 deepseek 系列）在 max_tokens 吃紧时会先推理——这里按方舟
    参数显式关闭思考（发言/主持/选人不需要推理链）。
    tools 非空时随请求绑定（选人调用的工具提交式，F-03）。
    """
    import httpx

    base = str(provider.get("base_url", "")).rstrip("/")
    body: dict[str, Any] = {
        "model": provider.get("model", ""),
        "messages": messages,
        "temperature": temperature,
        # 思考模型（deepseek 系）推理会吃掉输出预算，下限拉到 2048（阶段 4 真测结论）
        "max_tokens": max(max_tokens, 2048),
    }
    thinking_config = provider.get("thinking_config")
    if thinking == "off" or thinking_config is None:
        body["chat_template_kwargs"] = {"thinking": False}
    if tools:
        body["tools"] = tools
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            f"{base}/chat/completions",
            headers={"Authorization": f"Bearer {provider.get('api_key', '')}"},
            json=body,
        )
    if resp.status_code >= 400:
        raise RuntimeError(f"文字模型上游 {resp.status_code}: {resp.text[:200]}")
    data = resp.json()
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    usage = data.get("usage") or {}
    return message, usage


async def llm_call(
    provider: dict[str, Any],
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
    thinking: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """纯文本调用（发言/主持/摘要）。空输出视为失败。"""
    message, usage = await _post_chat(provider, messages, temperature, max_tokens, thinking)
    text = message.get("content") or ""
    if not text.strip():
        finish = message.get("finish_reason")
        has_reasoning = bool(message.get("reasoning_content"))
        raise RuntimeError(
            f"文字模型返回空输出（finish_reason={finish}, reasoning={has_reasoning}）"
        )
    return text, {"input_tokens": int(usage.get("prompt_tokens") or 0)}


async def llm_call_message(
    provider: dict[str, Any],
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
    thinking: str | None = None,
    tools: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """工具提交式调用（F-03 选人）：返回完整 assistant message（含 tool_calls）。"""
    message, _usage = await _post_chat(provider, messages, temperature, max_tokens, thinking, tools)
    return message


def _default_llm():
    provider = default_provider()
    if provider is None:
        raise RuntimeError("没有配置默认文字连接")
    return lambda messages, temperature, max_tokens, thinking="off": llm_call(
        provider, messages, temperature, max_tokens, "off"
    )


def _role_connection(session: RoomSession, role_id: str) -> dict[str, Any] | None:
    """角色自己指定的文字连接（F-24）：阵容里带编号且该连接存在且是文字类。"""
    member = session.cast.get(role_id) or {}
    return _role_connection_from_id(str(member.get("connectionId", "") or ""))


def _llm_for_role(session: RoomSession, role_id: str):
    """角色发言/摘要用它自己指定的连接；没指定（或连接已失效）用默认连接。

    无自带连接时回落 `_default_llm()`——保留整体替换缝隙（发言生成层的测试替身）。
    """
    record = _role_connection(session, role_id)
    if record is not None:
        provider = {
            "base_url": str(record.get("baseUrl", "")),
            "api_key": str(record.get("apiKey", "")),
            "model": str(record.get("model", "")),
            "thinking_config": record.get("thinkingConfig"),
        }
        return lambda messages, temperature, max_tokens, thinking="off": llm_call(
            provider, messages, temperature, max_tokens, "off"
        )
    return _default_llm()


# ----------------------------- 语音合成（计划 7 / 9.2） -----------------------------


def _tts_record() -> dict[str, Any] | None:
    """默认合成连接完整记录；未配置返回 None（按文字节奏展示）。"""
    try:
        return provider_store.default_connection("tts")
    except Exception:  # noqa: BLE001
        return None


# ----------------------------- 对局阵容（F-25） -----------------------------


def _builtin_character_for_slot(slot: str) -> dict[str, Any] | None:
    """槽位的内置角色（角色库被改删后建局的回落来源）。"""
    from ..store.library_data import DEFAULT_DEBATERS

    return next((c for c in DEFAULT_DEBATERS if c.get("slot") == slot), None)


def _cast_member_snapshot(
    role_id: str, character: dict[str, Any] | None, *, temporary: bool = False
) -> dict[str, Any]:
    """把一个角色固化成对局阵容成员（建局时快照，之后不随角色库变化）。"""
    char = character or _builtin_character_for_slot(role_id) or {}
    voices = {str(k): str(v) for k, v in (char.get("voices") or {}).items()}
    portrait = str(char.get("materialId", "") or "")
    if temporary:
        # 临时角色的初始配置（F-17）：音色/立绘留空时取该槽位内置角色，避免全员一个声音
        builtin = _builtin_character_for_slot(role_id) or {}
        if not voices:
            voices = {str(k): str(v) for k, v in (builtin.get("voices") or {}).items()}
        if not portrait:
            portrait = str(builtin.get("materialId", "") or "")
    return {
        "roleId": role_id,
        "characterId": str(char.get("id", "") or ""),
        "personaName": str(char.get("name", "") or ""),
        "publicDuty": str(char.get("publicDuty", "") or ""),
        "style": str(char.get("style", "") or ""),
        "voices": voices,
        "portrait": portrait,
        "connectionId": str(char.get("connectionId", "") or ""),
        "temporary": temporary,
    }


def build_cast(
    rules,
    preset: dict[str, Any] | None = None,
    temp_characters: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """建局时固化对局阵容（F-25）：槽位 → 角色快照。

    来源优先级：预设绑定的角色；没绑定（或绑定角色已不在库）取该槽位内置角色；
    指挥家带入的临时角色覆盖对应槽位。
    """
    bindings: dict[str, str] = {}
    if preset:
        for item in preset.get("cast") or []:
            slot = str(item.get("slot", ""))
            if slot:
                bindings[slot] = str(item.get("characterId", ""))
    overrides = {str(t.get("slot", "")): t for t in (temp_characters or []) if t.get("slot")}
    cast: dict[str, dict[str, Any]] = {}
    for role in rules.roles:
        if role.id in overrides:
            cast[role.id] = _cast_member_snapshot(role.id, overrides[role.id], temporary=True)
            continue
        character = library_store.get_character(bindings.get(role.id, ""))
        cast[role.id] = _cast_member_snapshot(role.id, character)
    return cast


def _restore_cast(snap_dict: dict[str, Any], rules, preset_name: str) -> dict[str, dict[str, Any]]:
    """重启恢复阵容：快照里有就直接用；旧快照没有则按预设回查建一份。"""
    saved = snap_dict.get("cast")
    if isinstance(saved, dict) and saved:
        return {str(k): dict(v) for k, v in saved.items() if isinstance(v, dict)}
    preset = next((p for p in library_store.list_presets() if p.get("name") == preset_name), None)
    return build_cast(rules, preset)


def _voice_for(session: RoomSession, role_id: str, record: dict[str, Any]) -> str | None:
    """角色音色：按合成连接代际取对应一代（9.2 两代不通用），缺则用目录首个。"""
    generation = str(record.get("generation", "3.0"))
    member = session.cast.get(role_id) or {}
    voice = (member.get("voices") or {}).get(generation)
    if not voice:
        voice = voices_lib.default_voice_id(generation)
    return voice or None


async def _synthesize_sentence(
    record: dict[str, Any], text: str, voice_id: str, speed_ratio: float
) -> bytes:
    """句级合成（独立函数便于测试注入）。"""
    from ..ai import tts as tts_mod

    return await tts_mod.synthesize(record, text, voice_id, speed_ratio=speed_ratio)


async def _pump_tts_audio(
    session: RoomSession, role_id: str, text: str, start_sentence: int = 0
) -> None:
    """逐句合成当前展示的发言并推送音频块（9.2）。

    - 用户当值角色不合成（7.6）；未配置合成连接直接返回（7.7 文字节奏兜底）；
    - 失败写公开事件流，文字照常展示（7.5）。
    """
    record = _tts_record()
    if record is None:
        return
    if role_id == "conductor" or session.engine.controller_of(role_id) == "user":
        return
    voice = _voice_for(session, role_id, record)
    if not voice:
        return
    from ..ai import tts as tts_mod

    sp = session.engine.stage_speech()
    speed = tts_mod.speed_ratio_for(sp.chars_per_minute)
    sentences = tts_mod.split_sentences(text)
    for idx in range(max(0, start_sentence), len(sentences)):
        if session.displaying is None or session.displaying["role_id"] != role_id:
            return  # 展示已切换/结束
        sentence = sentences[idx]
        try:
            pcm = await _synthesize_sentence(record, sentence, voice, speed)
        except Exception as e:  # noqa: BLE001
            event = session.engine.note_error("tts", f"语音合成失败，已按文字展示：{e}")
            session.persist([event])
            await session.broadcast_events([event])
            return
        duration_ms = int(tts_mod.pcm_duration_seconds(pcm) * 1000)
        await session.broadcast(
            {
                "type": "audio_chunk",
                "roleId": role_id,
                "sentence": idx,
                "pcm": base64.b64encode(pcm).decode("ascii"),
                "durationMs": duration_ms,
                "gameId": session.game_id,
            }
        )


def _kick_tts(session: RoomSession, start_sentence: int = 0) -> None:
    """为当前展示启动合成推送（先取消旧任务；不阻塞展示主流程）。"""
    if session.tts_task is not None and not session.tts_task.done():
        session.tts_task.cancel()
    displaying = session.displaying
    if displaying is None:
        return
    session.tts_task = asyncio.create_task(
        _pump_tts_audio(session, displaying["role_id"], displaying["text"], start_sentence)
    )


# ----------------------------- 语音输入（计划 8 / 9.3） -----------------------------


def _asr_record() -> dict[str, Any] | None:
    """默认识别连接完整记录；未配置返回 None。"""
    try:
        return provider_store.default_connection("asr")
    except Exception:  # noqa: BLE001
        return None


async def _asr_connect(record: dict[str, Any]):
    """建立识别连接（独立函数便于测试注入）。"""
    from ..ai.asr import AsrStream

    return await AsrStream.connect(record)


def _push_asr_partial(session: RoomSession) -> None:
    """增量文本有变化时推给页面。"""
    stream = session.asr_stream
    if stream is None:
        return
    text = stream.definite_text or stream.partial_text or ""
    if text and text != session.asr_partial:
        session.asr_partial = text
        asyncio.ensure_future(
            session.broadcast({"type": "asr_partial", "text": text, "gameId": session.game_id})
        )


async def _cmd_asr_start(session: RoomSession) -> None:
    """开一通识别连接：先到先得（重复请求先关旧的）。"""
    if session.asr_stream is not None:
        await session.asr_stream.close()
        session.asr_stream = None
    record = _asr_record()
    if record is None:
        await session.broadcast(
            {"type": "error", "detail": "未配置语音识别连接", "gameId": session.game_id}
        )
        return
    try:
        session.asr_stream = await _asr_connect(record)
        session.asr_partial = ""
    except Exception as e:  # noqa: BLE001
        session.asr_stream = None
        await session.broadcast(
            {"type": "error", "detail": f"识别连接失败：{e}", "gameId": session.game_id}
        )


async def _cmd_asr_audio(session: RoomSession, pcm_b64: str) -> None:
    """转发一包音频（gzip 由识别客户端内部处理），顺带推增量文本。"""
    stream = session.asr_stream
    if stream is None:
        return
    try:
        stream.send(base64.b64decode(pcm_b64))
    except Exception as e:  # noqa: BLE001
        await session.broadcast(
            {"type": "error", "detail": f"识别音频包发送失败：{e}", "gameId": session.game_id}
        )
        return
    _push_asr_partial(session)


async def _cmd_asr_stop(session: RoomSession) -> None:
    """发末包并等最终结果；失败保留已识别文字（页面据此提示可直接发送）。"""
    stream = session.asr_stream
    if stream is None:
        return
    session.asr_stream = None
    partial = (
        session.asr_partial
        or getattr(stream, "definite_text", "")
        or getattr(stream, "partial_text", "")
    )
    try:
        text = await stream.finish()
        await session.broadcast(
            {"type": "asr_final", "text": text, "failed": False, "gameId": session.game_id}
        )
    except Exception as e:  # noqa: BLE001
        await session.broadcast(
            {
                "type": "asr_final",
                "text": partial,
                "failed": True,
                "detail": str(e),
                "gameId": session.game_id,
            }
        )


# ----------------------------- 房间会话 -----------------------------


class RoomSession:
    """一场对局的房间：引擎 + 记忆 + 流水线 + 连接集合。"""

    def __init__(self, game_id: str, engine: GameEngine, memory: MemoryStore) -> None:
        self.game_id = game_id
        self.engine = engine
        self.memory = memory
        self.topic = ""
        self.hub: RoomHub | None = None
        self.connections: set[WebSocket] = set()
        # 流水线状态
        self.staged: dict[str, Any] | None = None  # {role_id, text}
        self.generate_task: asyncio.Task[None] | None = None
        self.generate_role: str | None = None  # 在途生成对应的角色（接管时取消用）
        self.displaying: dict[str, Any] | None = None  # {role_id, text, committed, boundary}
        self.displaying_committed = False
        # 展示编号（F-01）：每开始一条展示加一，随展示指令和快照下发
        self.display_seq = 0
        # 对局阵容（F-25）：槽位 → 角色快照，建局时固化、随快照持久化
        self.cast: dict[str, dict[str, Any]] = {}
        # 语音合成（计划 7）：当前展示的合成任务
        self.tts_task: asyncio.Task[None] | None = None
        # 语音输入（计划 8）：当前识别会话
        self.asr_stream: Any | None = None
        self.asr_partial: str = ""
        self.asr_finish_task: asyncio.Task[None] | None = None
        # 断线计时
        self.disconnect_timer: asyncio.TimerHandle | None = None
        # 待选计时（F-04）：用户发言后等待指定下一位的倒计时
        self.pending_timer: asyncio.TimerHandle | None = None
        self.pending_deadline: float | None = None  # time.monotonic() 截止点
        self.pending_suspended_remaining: float | None = None  # 暂停时冻结的剩余秒数
        # 用户发言展示的兜底计时（F-02）：页面 5 秒内没上报展示结束就自动推进
        self.display_fallback_timer: asyncio.TimerHandle | None = None
        self.display_fallback_deadline: float | None = None
        self.display_fallback_remaining: float | None = None  # 暂停时冻结的剩余秒数
        # 指挥家（计划 9 / F-14）：同一对局同一时刻只执行一件，消息循环只转交后台
        self.conductor_busy = False
        self.conductor_job: asyncio.Task[None] | None = None
        # 广播发送锁（F-14）：同一连接同一时刻只有一个任务在写
        self.send_lock = asyncio.Lock()
        # 舞台背景（计划 10）：素材 id，随快照下发给前端
        self.background_id = "background-room"
        # 编排指示（计划 10）：行动计数锚点（首次读取时初始化，避免重启后重复扣减）
        self.directive_marker: int | None = None
        # 运行锁：流水线推进互斥
        self.flow_lock = asyncio.Lock()

    # ---------- 广播 ----------

    async def broadcast(self, message: dict[str, Any]) -> None:
        data = json.dumps(message, ensure_ascii=False)
        async with self.send_lock:
            for ws in list(self.connections):
                try:
                    await ws.send_text(data)
                except Exception:  # noqa: BLE001 - 单连接失败不影响其他
                    self.connections.discard(ws)

    async def broadcast_events(self, events: list[GameEvent]) -> None:
        for e in events:
            await self.broadcast({"type": "event", "event": e.to_dict(), "gameId": self.game_id})

    # ---------- 持久化 ----------

    def persist(self, new_events: list[GameEvent] | None = None) -> None:
        snap = self.engine.snapshot()
        snap_dict = _snapshot_to_dict(snap)
        # 房间级状态随快照一起持久化（阶段 10：背景由指挥家生图后应用；F-25：对局阵容）
        snap_dict["backgroundId"] = self.background_id
        snap_dict["topic"] = self.topic
        snap_dict["cast"] = self.cast
        game_store.save_game(
            game_id=self.game_id,
            name=self.rules_game_name(),
            rules_package_id=self.engine.rules.game.id,
            preset=self.preset_name,
            status=self.engine.status,
            pause_reason=self.engine.pause_reason,
            stage_id=self.engine.stage().id if self.engine.stage() else None,
            actor=self.engine.actor,
            winner=self.engine.winner,
            ended_reason=self.engine.ended_reason,
            rules_json=self.rules_json,
            snapshot_json=json.dumps(snap_dict, ensure_ascii=False),
        )
        if new_events:
            game_store.save_events(self.game_id, [e.to_dict() for e in new_events])

    preset_name = ""
    rules_json = "{}"

    def rules_game_name(self) -> str:
        # 预设名通常已含玩法名（如「四对四辩论 · 演示速战」），避免拼接出重复词
        if self.preset_name:
            return self.preset_name
        return f"{self.engine.rules.game.name} · {self.engine.rules.game.id}"


def _snapshot_to_dict(snap) -> dict[str, Any]:
    return {
        "status": snap.status,
        "pause_reason": snap.pause_reason,
        "stage_index": snap.stage_index,
        "actor_pos": snap.actor_pos,
        "waiting_hosting": snap.waiting_hosting,
        "host_kind": snap.host_kind,
        "quota": snap.quota,
        "completed_actions": snap.completed_actions,
        "cross_n": snap.cross_n,
        "actor": snap.actor,
        "next_choice": snap.next_choice,
        "control": snap.control,
        "verdict": snap.verdict,
        "ended_reason": snap.ended_reason,
        "winner": snap.winner,
        "events": [e.to_dict() for e in snap.events],
        "pending_pick": snap.pending_pick,
        "pending_pick_by": snap.pending_pick_by,
        "reminded": list(snap.reminded),
    }


def _engine_from_snapshot(rules, snap_dict: dict[str, Any]) -> GameEngine:
    from dataclasses import fields as dc_fields

    from ..engine.core import EngineSnapshot, GameEvent

    snap = EngineSnapshot()
    known = {f.name for f in dc_fields(EngineSnapshot)}
    for key, value in snap_dict.items():
        if key not in known:
            continue
        if key == "events":
            snap.events = [GameEvent(**e) for e in value]
        else:
            setattr(snap, key, value)
    engine = GameEngine(rules)
    engine.restore(snap)
    return engine


# ----------------------------- 房间中心 -----------------------------


class RoomHub:
    """全部活跃房间。FastAPI lifespan 持有一个实例。"""

    def __init__(self) -> None:
        self.sessions: dict[str, RoomSession] = {}

    # ---------- 对局创建 / 恢复 ----------

    def create_game(self, preset_id: str, topic: str | None = None, name: str | None = None) -> str:
        preset = library_store.get_preset(preset_id)
        if preset is None:
            raise ValueError(f"玩法预设不存在：{preset_id}")
        from ..engine.model import parse_rule_package

        rules = parse_rule_package(preset["rulesPackage"])
        engine = GameEngine(rules)
        memory = MemoryStore()
        game_id = f"game-{uuid.uuid4().hex[:12]}"
        session = RoomSession(game_id, engine, memory)
        session.preset_name = preset["name"]
        session.topic = str(preset.get("topic", ""))
        session.rules_json = json.dumps(preset["rulesPackage"], ensure_ascii=False)
        session.cast = build_cast(rules, preset)
        _wire_memory(memory, engine, session.cast)
        scene = preset.get("scene") or {}
        background = str(scene.get("backgroundId") or "")
        if background and material_store.get_material(background):
            session.background_id = background
        _attach_hub(self, session)
        self.sessions[game_id] = session
        session.persist()
        # 新建对局自动成为当前对局（5.9）
        game_store.set_current(game_id)
        return game_id

    def rematch(self, game_id: str) -> str:
        """再来一局（F-23 / RQ-3）：只有已结束的对局可以再来一局。

        新对局继承原对局的最终配置：规则包、辩题（空则回落预设默认辩题）、
        对局阵容（含音色、立绘、模型，F-25 已固化）、背景。
        """
        old = game_store.load_game(game_id)
        if old is None:
            raise ValueError("原对局不存在")
        if old["status"] != "ended":
            raise ValueError(f"对局状态为 {old['status']}，只有已结束的对局可以再来一局")
        snap = json.loads(old["snapshot_json"])
        topic = str(snap.get("topic") or "")
        if not topic:
            preset = next(
                (p for p in library_store.list_presets() if p.get("name") == old["preset"]),
                None,
            )
            topic = str((preset or {}).get("topic", "") or "")
        return self.create_game_from_rules(
            json.loads(old["rules_json"]),
            name=old["name"],
            preset=old["preset"],
            topic=topic or None,
            cast=snap.get("cast"),
            background_id=str(snap.get("backgroundId") or "") or None,
        )

    def create_game_from_rules(
        self,
        rules_data: dict[str, Any],
        *,
        name: str,
        preset: str = "",
        topic: str | None = None,
        temp_characters: list[dict[str, Any]] | None = None,
        cast: dict[str, Any] | None = None,
        background_id: str | None = None,
    ) -> str:
        from ..engine.model import parse_rule_package

        rules = parse_rule_package(rules_data)
        engine = GameEngine(rules)
        memory = MemoryStore()
        game_id = f"game-{uuid.uuid4().hex[:12]}"
        session = RoomSession(game_id, engine, memory)
        session.preset_name = preset
        session.rules_json = json.dumps(rules_data, ensure_ascii=False)
        if topic is not None:
            session.topic = topic
        if cast:
            # F-23：再来一局等场景直接继承给定的阵容（含音色/立绘/连接/临时标记）
            session.cast = {str(k): dict(v) for k, v in cast.items() if isinstance(v, dict)}
        else:
            # 自定义规则包：库内角色按 slot 绑定（缺位回落内置角色），临时角色覆盖对应槽位
            session.cast = build_cast(rules, None, temp_characters)
        _wire_memory(memory, engine, session.cast)
        if background_id and material_store.get_material(background_id):
            session.background_id = background_id
        _attach_hub(self, session)
        self.sessions[game_id] = session
        session.persist()
        game_store.set_current(game_id)
        return game_id

    def get_session(self, game_id: str) -> RoomSession | None:
        session = self.sessions.get(game_id)
        if session is not None:
            return session
        # 从库里恢复
        row = game_store.load_game(game_id)
        if row is None:
            return None
        from ..engine.model import parse_rule_package

        rules = parse_rule_package(json.loads(row["rules_json"]))
        snap_dict = json.loads(row["snapshot_json"])
        engine = _engine_from_snapshot(rules, snap_dict)
        memory = MemoryStore()
        # 从事件流重建记忆（重启后记忆随之重建；压缩摘要另存 role_memories，见下方恢复）
        session = RoomSession(game_id, engine, memory)
        session.preset_name = row["preset"]
        session.rules_json = row["rules_json"]
        session.cast = _restore_cast(snap_dict, rules, row["preset"])
        _wire_memory(memory, engine, session.cast)
        background = str(snap_dict.get("backgroundId") or "")
        has_background = bool(background and material_store.get_material(background))
        session.background_id = background if has_background else "background-room"
        session.topic = str(snap_dict.get("topic") or "")
        # 从事件流重建角色记忆；压缩摘要从 role_memories 恢复（摘要覆盖的消息从头部丢弃）
        memory.commit_events([GameEvent(**e) for e in game_store.load_events(game_id)])
        _restore_memory_summaries(session, game_store.load_role_memories(game_id))
        _attach_hub(self, session)
        self.sessions[game_id] = session
        # 重启恢复到待选状态：立即规则代选，不让对局卡住（F-04 #10）
        if engine.pending_pick:
            events = engine.resolve_pending_choice(None)
            session.persist(events)
        return session

    def switch_current(self, game_id: str) -> None:
        """切走当前对局时，正在进行的原对局自动暂停（5.9）。"""
        old_id = game_store.get_current_game_id()
        if old_id and old_id != game_id:
            old = self.get_session(old_id)
            if old and old.engine.status == "running":
                _cancel_speech_synth(old)  # F-09：切走即停合成泵，不等断线计时
                event = old.engine.pause("user")
                _suspend_pending_timer(old)
                _suspend_display_fallback(old)
                old.persist([event])
        game_store.set_current(game_id)


def _wire_memory(memory: MemoryStore, engine: GameEngine, cast=None) -> None:
    roles = [(r.id, r.name, r.faction) for r in engine.rules.roles]
    memory.set_audience(
        [rid for rid, _n, _f in roles],
        name_of=lambda rid: next((n for i, n, _f in roles if i == rid), rid),
        faction_of=lambda rid: next((f for i, _n, f in roles if i == rid), ""),
    )
    # F-24：角色自带连接时，压缩阈值取该连接的窗口与压缩比
    for role_id, member in (cast or {}).items():
        record = _role_connection_from_id(str(member.get("connectionId", "") or ""))
        if record is None:
            continue
        memory.set_role_window(
            role_id,
            int(record.get("contextWindow") or 0),
            float(record.get("compressionRatio") or 0),
        )


def _role_connection_from_id(conn_id: str) -> dict[str, Any] | None:
    """按编号取文字类连接完整记录；不存在或非文字类返回 None。"""
    if not conn_id:
        return None
    record = provider_store.get_connection(conn_id)
    if record is None or (record.get("category") or "text") != "text":
        return None
    return record


def _restore_memory_summaries(session: RoomSession, saved: dict[str, dict[str, Any]]) -> None:
    """把落库的压缩摘要装回记忆（摘要覆盖的前若干条消息从重建结果里丢掉）。"""
    for role_id, item in saved.items():
        mem = session.memory.memory_of(role_id)
        count = max(0, int(item.get("summarizedCount", 0)))
        mem.messages = mem.messages[count:]
        mem.summary = str(item.get("summary", ""))
        mem.last_summarized_count = count
        mem.pending_chars = sum(m.chars for m in mem.messages)


# ----------------------------- 流水线 -----------------------------


async def run_hosting_turn(session: RoomSession, kind: str, extra_note: str = "") -> str | None:
    """主持回合（计划 5.3）：指挥家产出主持发言；失败重试一次后返回 None 走模板。"""
    engine = session.engine
    stage = engine.stage()
    topic = session.topic
    sides = "、".join(f.name for f in engine.rules.factions)
    if kind == "opening":
        task = f"比赛即将开始。请致开场主持词，介绍辩题「{topic}」与对阵双方（{sides}）。"
    elif kind == "verdict_announce":
        # 此刻 winner 尚未写入引擎（declare_result 才写），胜方在已确认的裁决里
        winner = (engine.verdict.winner if engine.verdict else "") or engine.winner or ""
        winner_name = next((f.name for f in engine.rules.factions if f.id == winner), winner)
        task = f"请致一句简短的宣布词：本场胜方是{winner_name}。感谢双方辩手。"
    else:
        prompt = stage.host_prompt if stage else ""
        task = f"阶段完成。请致一句简短的主持词完成过渡。{prompt}"
    if extra_note:
        task += f"（注意：{extra_note}）"

    llm = _default_llm()
    system = (
        "你是这场辩论赛的主持人（指挥家）。只负责主持与裁决，不参赛。"
        "主持词要简短、口语化、一次说完，不要使用任何格式符号。"
    )
    for attempt in range(2):
        try:
            text, _usage = await llm(
                [{"role": "system", "content": system}, {"role": "user", "content": task}],
                0.7,
                256,
                "off",
            )
            if text.strip():
                return text.strip()
        except Exception as e:  # noqa: BLE001 - 重试一次后走模板
            logger.warning("[room] 主持回合第 %d 次失败：%s", attempt + 1, e)
    return None


async def propose_verdict_with_llm(
    session: RoomSession, user_note: str = ""
) -> tuple[str, str] | None:
    """裁决阶段：指挥家阅读完整对局提出裁决（胜方与理由）。失败返回 None。"""
    engine = session.engine
    transcript = "\n".join(
        f"{e.source}：{e.payload.get('text', '')}" for e in engine.events if e.type == "speech"
    )
    factions = {f.id: f.name for f in engine.rules.factions}
    llm = _default_llm()
    system = (
        f"你是辩论赛主持人，现在要做最终裁决。可用阵营：{factions}。"
        '请阅读完整对局记录，输出 JSON：{"winner": "阵营id", "reason": "裁决理由（100字内）"}。'
        "只输出 JSON。"
    )
    note = f"\n用户对上次裁决的意见：{user_note}" if user_note else ""
    for attempt in range(2):
        try:
            text, _usage = await llm(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": f"对局记录：\n{transcript}{note}"},
                ],
                0.3,
                512,
                "off",
            )
            data = json.loads(text.strip().strip("`").removeprefix("json").strip())
            winner = str(data.get("winner", ""))
            reason = str(data.get("reason", ""))
            if winner in factions and reason:
                return winner, reason
        except Exception as e:  # noqa: BLE001
            logger.warning("[room] 裁决提案第 %d 次失败：%s", attempt + 1, e)
    return None


#: 全局唯一房间中心（HTTP 路由与 WebSocket 端点共用）
hub = RoomHub()


def snapshot_for_route(session: RoomSession) -> dict[str, Any]:
    """HTTP 详情路由的实时数据（复用快照载荷）。"""
    payload = _snapshot_payload(session)
    payload["name"] = session.rules_game_name()
    # 详情页展示指示全量（含已失效/已撤销）；实时房间只需生效中的
    payload["directivesAll"] = game_store.list_directives(session.game_id, status=None)
    return payload


def directive_hits(target: str, role_id: str, faction: str) -> bool:
    """编排指示作用范围是否覆盖某个角色。"""
    return target in ("all", role_id, f"faction:{faction}")


def role_perspective(game_id: str, role_id: str) -> dict[str, Any] | None:
    """对局详情：单个角色的可见视角（消息、关键事实、摘要，计划 11.3）。"""
    session = hub.get_session(game_id)
    if session is None:
        return None
    engine = session.engine
    role = engine.role(role_id)
    if role is None:
        return None
    mem = session.memory.memory_of(role_id)
    faction = next((f for f in engine.rules.factions if f.id == role.faction), None)
    directives = [
        d
        for d in game_store.list_directives(game_id)
        if directive_hits(str(d["target"]), role_id, role.faction)
    ]
    return {
        "gameId": game_id,
        "role": {
            "id": role.id,
            "name": role.name,
            "faction": role.faction,
            "factionName": faction.name if faction else role.faction,
            "duty": role.duty,
        },
        "topic": session.topic,
        "status": engine.status,
        "messages": [{"role": m.role, "content": m.content} for m in mem.messages],
        "summary": mem.summary,
        "keyFacts": {
            "stage": engine.stage().name if engine.stage() else "",
            "stageTask": _stage_task(engine) if engine.stage() else "",
            "quotaLeftSec": round(engine.quota_left(role_id), 1),
            "allowedChars": engine.allowed_chars_for(role_id),
            "controller": engine.controller_of(role_id),
            "stageTotalSec": (
                engine.stage_speech().seconds if engine.stage() is not None else None
            ),
            "winner": engine.winner,
            "compressed": mem.compress_count > 0 or bool(mem.summary),
            "totalMessages": len(mem.messages) + mem.last_summarized_count,
            "directives": [str(d["text"]) for d in directives],
        },
        "directives": directives,
    }


def build_brief(session: RoomSession, role_id: str) -> speaker.RoleBrief:
    engine = session.engine
    role = engine.role(role_id)
    member = session.cast.get(role_id) or {}
    # F-30：提示词里用阵营名称，不用 pro/con 这类内部代号
    faction = next((f for f in engine.rules.factions if f.id == role.faction), None)
    return speaker.RoleBrief(
        role_id=role_id,
        name=role.name,
        faction=faction.name if faction else role.faction,
        duty=role.duty,
        style=str(member.get("style", "")),
        topic=session.topic,
        stage_name=engine.stage().name if engine.stage() else "",
        stage_task=_stage_task(engine),
        allowed_chars=engine.allowed_chars_for(role_id),
        quota_left_sec=engine.quota_left(role_id),
        public_duty=str(member.get("publicDuty", "")),
        remind_at_sec=engine.rules.speech_defaults.low_quota_remind_sec,
        orchestrations=directive_texts_for(session, role_id),
    )


def _stage_task(engine: GameEngine) -> str:
    stage_id = engine.stage().id if engine.stage() else ""
    return {
        "opening": "完成开篇立论：亮明本方立场并给出主要论据",
        "cross": "攻辩质询：向对方质询或回应质询",
        "free": "自由辩论：反驳对方、巩固本方立场",
        "summary": "总结陈词：收束本方立场，回应全场交锋",
    }.get(stage_id, "按规则发言")


async def generate_for_actor(session: RoomSession, role_id: str) -> None:
    """生成当前 AI 行动者的发言并暂存（截断到允许字数）。

    发言与压缩摘要都用角色自己指定的文字连接（F-24）；没指定用默认连接。
    自由辩论候选多于 1 个时，选人调用与发言生成并发（F-03）：
    同一份角色状态与历史、不增加等待；选人失败不影响发言。
    """
    engine = session.engine
    llm = _llm_for_role(session, role_id)
    await _compress_memory_if_needed(session, role_id, llm)
    brief = build_brief(session, role_id)
    history = session.memory.context_messages(role_id)
    rules_name = engine.rules.game.name

    pick_task: asyncio.Task | None = None
    candidates = engine.legal_candidates()
    if len(candidates) > 1:
        named = [(rid, (engine.role(rid).name if engine.role(rid) else rid)) for rid in candidates]
        pick_llm = pick_llm_for_role(session, role_id)
        pick_task = asyncio.create_task(
            speaker.pick_next_candidate(
                llm=pick_llm,
                brief=brief,
                rules_name=rules_name,
                history=history,
                candidates=named,
            )
        )
    try:
        text, usage = await speaker.generate_speech(
            llm=llm,
            brief=brief,
            rules_name=rules_name,
            history=history,
        )
    except BaseException:
        if pick_task is not None and not pick_task.done():
            pick_task.cancel()
        raise
    next_choice: str | None = None
    if pick_task is not None:
        try:
            next_choice = await pick_task
        except Exception as e:  # noqa: BLE001 - 选人失败不影响发言，交规则代选
            logger.warning("[room] %s 选人调用失败，交由规则代选：%s", role_id, e)
    quota = engine.allowed_chars_for(role_id)
    shown = truncate_to_quota(text, quota)
    session.staged = {
        "role_id": role_id,
        "text": shown,
        "truncated": len(shown) < len(text),
        "next_choice": next_choice,
    }
    session.memory.record_usage(role_id, speaker.parse_usage(usage))


def pick_llm_for_role(session: RoomSession, role_id: str) -> speaker.ToolLlmCall:
    """选人调用的模型入口（F-03）：角色自己的连接 + 工具提交（测试可整体替换）。"""
    record = _role_connection(session, role_id)
    if record is not None:
        provider = {
            "base_url": str(record.get("baseUrl", "")),
            "api_key": str(record.get("apiKey", "")),
            "model": str(record.get("model", "")),
            "thinking_config": record.get("thinkingConfig"),
        }
    else:
        provider = default_provider()
        if provider is None:
            raise RuntimeError("没有配置默认文字连接")

    async def call(messages, temperature, max_tokens, thinking, tools):
        return await llm_call_message(provider, messages, temperature, max_tokens, thinking, tools)

    return call


async def _compress_memory_if_needed(session: RoomSession, role_id: str, llm) -> None:
    """发言前按角色独立判断容量压缩（计划 7.3/7.4）：摘要失败不中断比赛。"""
    memory = session.memory
    if not memory.needs_compression(role_id):
        return
    role = session.engine.role(role_id)
    name = role.name if role is not None else role_id

    async def summarize(_role_id: str, transcript: str) -> str:
        text, _usage = await llm(
            [
                {
                    "role": "system",
                    "content": f"你是{name}，正在参加一场语言游戏。请用第一人称概括以下早期对话，"
                    "保留立场、关键论据与对手观点，不要编造；只输出摘要正文。",
                },
                {"role": "user", "content": transcript},
            ],
            0.2,
            512,
            "off",
        )
        return text

    if await memory.compress_async(role_id, summarize=summarize):
        mem = memory.memory_of(role_id)
        game_store.save_role_memory(
            session.game_id,
            role_id,
            summary=mem.summary,
            summarized_count=mem.last_summarized_count,
        )
        logger.info(
            "[memory] 角色 %s 记忆已压缩：保留 %d 条，摘要 %d 字",
            role_id,
            len(mem.messages),
            len(mem.summary),
        )


# ----------------------------- WebSocket 端点 -----------------------------


async def room_websocket(websocket: WebSocket, game_id: str) -> None:
    """房间通道端点：/ws/room/{game_id}（使用模块级 hub 单例）。"""
    session = hub.get_session(game_id)
    if session is None:
        await websocket.close(code=4404)
        return
    await websocket.accept()
    session.connections.add(websocket)
    _cancel_disconnect_timer(session)
    try:
        # 加入即发快照（计划 11.2 / 5.8：断线回来拿完整快照续播）
        await websocket.send_text(
            json.dumps({"type": "snapshot", **_snapshot_payload(session)}, ensure_ascii=False)
        )
        # 运行中且流水线空闲（快照无展示）时推进一步：重启恢复/掉线期间
        # 可能漏掉生成触发，进场即续播
        if (
            session.engine.status == "running"
            and session.displaying is None
            and not session.engine.waiting_hosting
        ):
            await _advance_pipeline(session)
        while True:
            raw = await websocket.receive_text()
            message = json.loads(raw)
            await _handle_message(hub, session, websocket, message)
    except WebSocketDisconnect:
        session.connections.discard(websocket)
        if not session.connections:
            _cancel_speech_synth(session)  # F-09：最后一个连接离开立即停合成泵
        _arm_disconnect_timer(session, hub)
    except Exception as e:  # noqa: BLE001
        logger.exception("[room] 房间异常：%s", e)
        session.connections.discard(websocket)
        if not session.connections:
            _cancel_speech_synth(session)
        _arm_disconnect_timer(session, hub)


def _cancel_disconnect_timer(session: RoomSession) -> None:
    if session.disconnect_timer is not None:
        session.disconnect_timer.cancel()
        session.disconnect_timer = None


def _arm_disconnect_timer(session: RoomSession, hub: RoomHub) -> None:
    """观看端断开 15 秒自动暂停（Q-7）。"""
    if session.connections:
        return
    loop = asyncio.get_event_loop()

    def _pause() -> None:
        if session.connections or session.engine.status != "running":
            return
        event = session.engine.pause("viewer_lost")
        _suspend_pending_timer(session)
        _suspend_display_fallback(session)
        session.persist([event])

    session.disconnect_timer = loop.call_later(VIEWER_LOST_TIMEOUT_S, _pause)


def _cancel_speech_synth(session: RoomSession) -> None:
    """立即取消当前展示的合成泵（F-09：断开/自动暂停不等 15 秒）。"""
    if session.tts_task is not None and not session.tts_task.done():
        session.tts_task.cancel()


async def pause_game_session(session: RoomSession, reason: str = "user") -> GameEvent:
    """统一暂停入口（F-09）：暂停引擎、取消合成任务、挂起计时并保存。

    用户暂停、观看端断开、自动暂停都走这里；生成中的发言任务照旧跑完并暂存。
    """
    event = session.engine.pause(reason)  # type: ignore[arg-type]
    _cancel_speech_synth(session)
    _suspend_pending_timer(session)
    _suspend_display_fallback(session)
    session.persist([event])
    return event


# ----------------------------- 用户发言展示兜底（F-02） -----------------------------

USER_DISPLAY_FALLBACK_S = 5.0


def _arm_display_fallback(session: RoomSession) -> None:
    """用户发言的展示指令下发后启动 5 秒兜底：页面没上报展示结束就自动推进。"""
    _cancel_display_fallback(session)
    session.display_fallback_deadline = time.monotonic() + USER_DISPLAY_FALLBACK_S
    loop = asyncio.get_event_loop()
    session.display_fallback_timer = loop.call_later(
        USER_DISPLAY_FALLBACK_S,
        lambda: asyncio.ensure_future(_on_display_fallback(session)),
    )


def _cancel_display_fallback(session: RoomSession) -> None:
    if session.display_fallback_timer is not None:
        session.display_fallback_timer.cancel()
        session.display_fallback_timer = None
    session.display_fallback_deadline = None
    session.display_fallback_remaining = None


def _suspend_display_fallback(session: RoomSession) -> None:
    """暂停时冻结兜底倒计时（继续后按剩余时间走完）。"""
    if session.display_fallback_timer is not None:
        session.display_fallback_timer.cancel()
        session.display_fallback_timer = None
    if session.display_fallback_deadline is not None:
        session.display_fallback_remaining = max(
            0.0, session.display_fallback_deadline - time.monotonic()
        )


async def _on_display_fallback(session: RoomSession) -> None:
    _cancel_display_fallback(session)
    if session.displaying is None:
        return
    await _cmd_display_ended(session)


def _resume_display_fallback(session: RoomSession) -> None:
    """继续对局后按冻结的剩余时间恢复兜底倒计时。"""
    if session.display_fallback_remaining is None:
        return
    remaining = session.display_fallback_remaining
    session.display_fallback_remaining = None
    if session.displaying is None or remaining <= 0:
        _cancel_display_fallback(session)
        return
    session.display_fallback_deadline = time.monotonic() + remaining
    loop = asyncio.get_event_loop()
    session.display_fallback_timer = loop.call_later(
        remaining, lambda: asyncio.ensure_future(_on_display_fallback(session))
    )


# ----------------------------- 指挥家后台执行（F-14） -----------------------------


async def _broadcast_busy(session: RoomSession, busy: bool) -> None:
    """忙碌状态广播：本局所有连接据此禁用/恢复输入框与「同意」按钮。"""
    await session.broadcast(
        {"type": "conductor_event", "kind": "busy", "busy": busy, "gameId": session.game_id}
    )
    await session.broadcast({"type": "game_update", **_snapshot_payload(session)})


def _start_conductor_job(session: RoomSession, factory) -> None:
    """把一件指挥家工作转交后台执行（同一对局同一时刻只执行一件）。

    调用方必须先确认空闲（忙碌期间的指令在入口拒绝，RQ-1 不排队）。
    """
    session.conductor_job = asyncio.create_task(_run_conductor_job(session, factory))


async def _run_conductor_job(session: RoomSession, factory) -> None:
    session.conductor_busy = True
    try:
        await _broadcast_busy(session, True)
    except Exception:  # noqa: BLE001 - 广播失败不阻塞执行
        logger.warning("[room] 忙碌状态广播失败", exc_info=True)
    try:
        await factory()
    except Exception as e:  # noqa: BLE001 - 后台任务不抛未捕获异常
        logger.exception("[room] 指挥家后台任务失败：%s", e)
    finally:
        session.conductor_busy = False
        session.conductor_job = None
        try:
            await _broadcast_busy(session, False)
        except Exception:  # noqa: BLE001
            logger.warning("[room] 空闲状态广播失败", exc_info=True)


async def wait_conductor_idle(session: RoomSession, timeout: float = 5.0) -> bool:
    """测试钩子（F-14 #10）：等待这一局的指挥家后台任务执行结束。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = session.conductor_job
        if not session.conductor_busy and (job is None or job.done()):
            return True
        await asyncio.sleep(0.02)
    return False


# ----------------------------- 待选计时（F-04） -----------------------------

PENDING_CHOICE_TIMEOUT_S = 15.0


def _cancel_pending_timer(session: RoomSession) -> None:
    if session.pending_timer is not None:
        session.pending_timer.cancel()
        session.pending_timer = None
    session.pending_deadline = None
    session.pending_suspended_remaining = None


def _arm_pending_timer(session: RoomSession, seconds: float | None = None) -> None:
    """进入/恢复待选：启动规则代选倒计时（暂停恢复时按剩余秒数续计时）。"""
    _cancel_pending_timer(session)
    wait = PENDING_CHOICE_TIMEOUT_S if seconds is None else max(0.0, seconds)
    session.pending_deadline = time.monotonic() + wait
    loop = asyncio.get_event_loop()
    session.pending_timer = loop.call_later(
        wait, lambda: asyncio.ensure_future(_on_pending_timeout(session))
    )


def _suspend_pending_timer(session: RoomSession) -> None:
    """暂停时挂起待选计时：取消定时器并冻结剩余秒数（暂停期间不代选）。"""
    if session.pending_timer is not None:
        session.pending_timer.cancel()
        session.pending_timer = None
    if session.pending_deadline is not None:
        session.pending_suspended_remaining = max(0.0, session.pending_deadline - time.monotonic())


def pending_remaining_sec(session: RoomSession) -> float:
    if not session.engine.pending_pick:
        return 0.0
    if session.pending_suspended_remaining is not None:
        return session.pending_suspended_remaining  # 挂起中：剩余时间冻结
    if session.pending_deadline is None:
        return PENDING_CHOICE_TIMEOUT_S
    return max(0.0, session.pending_deadline - time.monotonic())


async def _on_pending_timeout(session: RoomSession) -> None:
    """待选计时到期：规则代选并推进流水线。"""
    _cancel_pending_timer(session)
    engine = session.engine
    if not engine.pending_pick or engine.status != "running":
        return
    await _resolve_pending_choice(session, None)


async def _resolve_pending_choice(session: RoomSession, role_id: str | None) -> None:
    """处理待选（用户点选 / 计时到期）：流转行动权并推进流水线（F-04）。"""
    _cancel_pending_timer(session)
    engine = session.engine
    events = engine.resolve_pending_choice(role_id)
    session.persist(events)
    await session.broadcast_events(events)
    await session.broadcast({"type": "game_update", **_snapshot_payload(session)})
    await _advance_pipeline(session)


# ----------------------------- 编排指示（计划 10） -----------------------------


def _tick_directives(session: RoomSession) -> None:
    """按行动/阶段/事件结算编排指示（惰性结算，读取前调用）。"""
    engine = session.engine
    active = game_store.list_directives(session.game_id)
    if not active:
        session.directive_marker = None
        return
    total_speeches = sum(1 for e in engine.events if e.type == "speech")
    marker = session.directive_marker
    session.directive_marker = total_speeches
    delta = 0 if marker is None else max(0, total_speeches - marker)
    stage_id = engine.stage().id if engine.stage() else ""
    for d in active:
        if engine.status == "ended":
            game_store.update_directive(d["id"], status="expired")
            continue
        kind = d["expiryKind"]
        if kind == "actions" and delta:
            remaining = d["remaining"] - delta
            if remaining <= 0:
                game_store.update_directive(d["id"], remaining=0, status="expired")
            else:
                game_store.update_directive(d["id"], remaining=remaining)
        elif kind == "stage" and stage_id != d["expiryValue"]:
            game_store.update_directive(d["id"], status="expired")
        elif kind == "event":
            seq = d.get("createdSeq") or 0
            if any(e.type == d["expiryValue"] and e.seq > seq for e in engine.events):
                game_store.update_directive(d["id"], status="expired")


def directive_texts_for(session: RoomSession, role_id: str) -> list[str]:
    """某角色当前生效的编排指示（只注入生成上下文，不写长期记忆）。"""
    _tick_directives(session)
    role = session.engine.role(role_id)
    out: list[str] = []
    for d in game_store.list_directives(session.game_id):
        target = d["target"]
        if target == "all" or target == role_id:
            out.append(d["text"])
        elif target.startswith("faction:") and role is not None:
            if target.split(":", 1)[1] == role.faction:
                out.append(d["text"])
    return out


def _snapshot_payload(session: RoomSession) -> dict[str, Any]:
    _tick_directives(session)
    engine = session.engine
    displaying = None
    if session.displaying:
        displaying = {
            "roleId": session.displaying["role_id"],
            "text": session.displaying["text"],
            "committed": session.displaying_committed,
            # F-02：用户发言的纯文字展示标记（不合成语音；页面据此立即显示）
            "userSpeech": bool(session.displaying.get("user_speech")),
            "resumeFrom": session.displaying.get("boundary", 0),
            **_display_markers(session),
        }
    # 暂停保留行动权：快照仍指出恢复后的行动者（引擎语义保持"暂停不产出行动者"）
    actor = engine.current_actor()
    if actor is None and engine.status == "paused" and not engine.waiting_hosting:
        actor = engine.actor
    # 用户当值时给出余额字数与阶段总额（文字接管输入框用，计划 6）
    user_turn = actor is not None and actor != "conductor" and engine.controller_of(actor) == "user"
    allowed_chars = engine.allowed_chars_for(actor) if user_turn else None
    stage_total_sec = (
        engine.stage_speech().seconds
        if user_turn and engine.stage() is not None and engine.stage().action.kind != "conductor"
        else None
    )
    return {
        "gameId": session.game_id,
        "status": engine.status,
        "pauseReason": engine.pause_reason,
        "stage": {
            "id": engine.stage().id,
            "name": engine.stage().name,
        }
        if engine.stage()
        else None,
        "actor": actor,
        "controller": engine.controller_of_actor(),
        "allowedChars": allowed_chars,
        "stageTotalSec": stage_total_sec,
        "quota": {k: round(v, 1) for k, v in engine.quota.items()},
        "waitingHosting": engine.waiting_hosting,
        "hostKind": engine.host_kind,
        "verdict": dict(
            winner=engine.verdict.winner,
            reason=engine.verdict.reason,
            status=engine.verdict.status,
        )
        if engine.verdict
        else None,
        "winner": engine.winner,
        "displaying": displaying,
        "staged": session.staged,
        "control": dict(engine.control),
        # 指挥家忙碌状态（F-14 #8）：前端据此禁用/恢复输入框与「同意」按钮
        "conductorBusy": session.conductor_busy,
        # 待选信息（F-04）：by=上一位发言者，candidates=合法候选，remainingSec=剩余倒计时
        "pendingChoice": {
            "by": engine.pending_pick_by or engine.actor,
            "candidates": engine.legal_candidates_from(engine.pending_pick_by or engine.actor),
            "remainingSec": round(pending_remaining_sec(session), 1),
        }
        if engine.pending_pick
        else None,
        "statistics": engine.statistics() if engine.status == "ended" else None,
        "events": [e.to_dict() for e in engine.events],
        "pending": game_store.list_open_pendings(session.game_id),
        "topic": session.topic,
        "roles": [
            {"id": r.id, "name": r.name, "faction": r.faction, "duty": r.duty}
            for r in engine.rules.roles
        ],
        "factions": [{"id": f.id, "name": f.name} for f in engine.rules.factions],
        "gameName": engine.rules.game.name,
        "presetName": session.preset_name,
        "backgroundId": session.background_id,
        # 对局阵容（F-25）：主标签是规则角色名（roles），人设名与立绘都从对局阵容取
        "cast": [session.cast[r.id] for r in engine.rules.roles if r.id in session.cast],
        "castMaterials": {
            role_id: str(member.get("portrait", "")) for role_id, member in session.cast.items()
        },
        "directives": game_store.list_directives(session.game_id),
    }


async def _handle_message(
    hub: RoomHub, session: RoomSession, websocket: WebSocket, message: dict[str, Any]
) -> None:
    mtype = message.get("type")
    engine = session.engine
    try:
        if mtype == "start":
            await _cmd_start(hub, session)
        elif mtype == "pause":
            if engine.status == "running":
                event = await pause_game_session(session, "user")
                await session.broadcast(
                    {"type": "event", "event": event.to_dict(), "gameId": session.game_id}
                )
                await session.broadcast({"type": "game_update", **_snapshot_payload(session)})
        elif mtype == "resume":
            await _cmd_resume(session)
        elif mtype == "takeover":
            await _cmd_takeover(session, str(message.get("roleId", "")))
        elif mtype == "release":
            await _cmd_release(session, str(message.get("roleId", "")))
        elif mtype == "submit_speech":
            await _cmd_submit_speech(session, message)
        elif mtype == "assign_next":
            event = engine.set_next_choice(str(message.get("roleId", "")))
            session.persist([event])
            await session.broadcast(
                {"type": "event", "event": event.to_dict(), "gameId": session.game_id}
            )
        elif mtype == "pick_next":
            # 待选期间的点选（F-04）：合法立即流转；非法报错、选人条不关闭
            if not engine.pending_pick:
                raise EngineError("当前不在等待指定下一位")
            await _resolve_pending_choice(session, str(message.get("roleId", "")))
        elif mtype == "display_started":
            await _cmd_display_started(session)
        elif mtype == "audio_sync":
            # 断线重连/服务重启：从句边界重新合成剩余句子（7.4）
            _kick_tts(session, max(0, int(message.get("sentence", 0))))
        elif mtype == "asr_start":
            # 连接建立可能秒级耗时，不阻塞房间消息循环
            asyncio.ensure_future(_cmd_asr_start(session))
        elif mtype == "asr_audio":
            await _cmd_asr_audio(session, str(message.get("pcm", "")))
        elif mtype == "asr_stop":
            # 等最终结果可能秒级耗时，同样后台执行
            session.asr_finish_task = asyncio.ensure_future(_cmd_asr_stop(session))
        elif mtype == "display_progress":
            if session.displaying is not None:
                session.displaying["boundary"] = int(message.get("sentenceIndex", 0))
        elif mtype == "display_ended":
            await _cmd_display_ended(session)
        elif mtype == "conductor_chat":
            # F-14：回合转交后台，循环立即返回；忙碌期间在入口拒绝
            await _cmd_conductor_chat(session, str(message.get("text", "")), websocket)
        elif mtype == "resolve_pending":
            await _cmd_resolve_pending(session, message, websocket)
        else:
            await websocket.send_text(
                json.dumps(
                    {"type": "error", "detail": f"未知消息类型：{mtype}"}, ensure_ascii=False
                )
            )
    except EngineError as e:
        await websocket.send_text(
            json.dumps({"type": "error", "detail": str(e)}, ensure_ascii=False)
        )
    except Exception as e:  # noqa: BLE001
        logger.exception("[room] 消息处理失败：%s", e)
        await websocket.send_text(
            json.dumps({"type": "error", "detail": str(e)}, ensure_ascii=False)
        )


async def start_game_session(hub: RoomHub, session: RoomSession) -> RoomSession | None:
    """开始一个待开始对局；其他进行中的对局自动暂停并通知其观看端（5.9 / F-09）。

    返回被自动暂停的原对局（没有则 None）。
    """
    old: RoomSession | None = None
    for game_id, candidate in list(hub.sessions.items()):
        if game_id == session.game_id or candidate.engine.status != "running":
            continue
        event = await pause_game_session(candidate, "user")
        await candidate.broadcast_events([event])
        await candidate.broadcast({"type": "game_update", **_snapshot_payload(candidate)})
        if old is None:
            old = candidate
    hub.switch_current(session.game_id)
    events = session.engine.start()
    session.persist(events)
    await session.broadcast_events(events)
    await session.broadcast({"type": "game_update", **_snapshot_payload(session)})
    await _run_hosting(session, "opening")
    return old


async def _cmd_start(hub: RoomHub, session: RoomSession) -> None:
    await start_game_session(hub, session)


async def resume_game_session(session: RoomSession) -> None:
    """继续暂停中的对局：恢复事件 + 推进流水线。"""
    engine = session.engine
    if engine.status != "paused":
        return
    event = engine.resume()
    session.persist([event])
    await session.broadcast({"type": "event", "event": event.to_dict(), "gameId": session.game_id})
    await session.broadcast({"type": "game_update", **_snapshot_payload(session)})
    # 待选中：按剩余时间恢复计时（暂停期间不代选，F-04 #8）
    if engine.pending_pick:
        remaining = pending_remaining_sec(session)
        if remaining <= 0:
            await _resolve_pending_choice(session, None)
            return
        _arm_pending_timer(session, remaining)
        return
    # 用户发言展示的兜底倒计时按冻结的剩余时间恢复（F-02 #5）
    _resume_display_fallback(session)
    # 恢复流水线：等待主持则跑主持，否则推进生成/展示
    await _advance_pipeline(session)


async def _cmd_resume(session: RoomSession) -> None:
    await resume_game_session(session)


async def _run_hosting(session: RoomSession, kind: str) -> None:
    """跑一次主持回合：LLM 产出 → host_complete；失败走模板。

    F-14 #7：LLM 期间对局状态可能被房间命令改变（最典型：主持还没说完用户点了
    暂停）——host_complete 遇到状态不符时按「操作不生效」处理并写错误事件，
    不抛未捕获异常；冲突以暂停为准（RQ-11）。
    """
    session.persist()
    announcement = await run_hosting_turn(session, kind)
    engine = session.engine
    if engine.status != "running" or not engine.waiting_hosting:
        event = engine.note_error("hosting", "主持回合完成时对局已不在等待主持，主持词未生效")
        session.persist([event])
        await session.broadcast_events([event])
        return
    events = engine.host_complete(announcement, error=None if announcement else "主持回合失败")
    session.persist(events)
    await session.broadcast_events(events)
    await session.broadcast({"type": "game_update", **_snapshot_payload(session)})
    # 主持发言进入角色记忆（计划 5.3：正式事件）
    session.memory.commit_events([e for e in events if e.type == "host_message"])
    await _advance_pipeline(session)


async def _advance_pipeline(session: RoomSession) -> None:
    """推进流水线：主持回合 → 裁决提案 → AI 行动者生成；用户当值等待。"""
    engine = session.engine
    if engine.status != "running":
        return
    if engine.pending_pick:
        # 待选中：行动权未流转，等点选或计时到期（F-04）
        return
    if engine.waiting_hosting:
        # 阶段收尾：就地跑主持回合（host_complete 后递归推进下一阶段）
        await _run_hosting(session, engine.host_kind or "stage_end")
        return
    if engine.stage() and engine.stage().action.kind == "conductor":
        await _trigger_verdict(session)
        return
    actor = engine.current_actor()
    if actor is None:
        return
    if engine.controller_of_actor() == "user":
        # 用户当值：等待用户发言（页面按 snapshot.actor 提示）
        await session.broadcast({"type": "game_update", **_snapshot_payload(session)})
        return
    async with session.flow_lock:
        if session.staged is not None or session.generate_task is not None:
            return
        session.generate_role = actor
        session.generate_task = asyncio.create_task(_generate_task(session, actor))


async def _generate_task(session: RoomSession, role_id: str) -> None:
    try:
        await generate_for_actor(session, role_id)
        # 生成期间被接管：结果作废（计划 6，脚本化生成可能不挂起导致取消收效晚于产出）
        if session.engine.controller_of(role_id) == "user":
            if session.staged is not None and session.staged["role_id"] == role_id:
                session.staged = None
            return
        await session.broadcast(
            {"type": "next_ready", "roleId": role_id, "gameId": session.game_id}
        )
        if session.displaying is None:
            await _show_staged(session)
    except SpeechError as e:
        # 三次失败：暂停并保留行动权（计划 5.10）
        event = session.engine.pause("error")
        session.persist([event])
        await session.broadcast_events([event])
        await session.broadcast({"type": "game_update", **_snapshot_payload(session)})
        await session.broadcast({"type": "error", "detail": str(e), "gameId": session.game_id})
    except asyncio.CancelledError:
        if session.staged is not None and session.staged["role_id"] == role_id:
            session.staged = None
        raise
    finally:
        session.generate_task = None
        session.generate_role = None


def _begin_display(
    session: RoomSession,
    role_id: str,
    text: str,
    *,
    user_speech: bool,
    next_choice: str | None = None,
) -> None:
    """开始一条新的展示：编号加一，并记下每句的起止位置（F-01）。

    句子位置与语音合成用同一段切法，页面照着它揭示文字、不再自己切句，
    句子序号两边才对得上。
    """
    from ..ai import tts as tts_mod

    session.display_seq += 1
    session.displaying = {
        "role_id": role_id,
        "text": text,
        "boundary": 0,
        "next_choice": next_choice,
        "user_speech": user_speech,
        "seq": session.display_seq,
        "spans": tts_mod.sentence_offsets(text),
    }


def _display_markers(session: RoomSession) -> dict[str, Any]:
    """当前展示的编号与每句起止位置（F-01）：展示指令和快照都带上。

    页面靠编号判断「还是同一条展示」，状态更新不会把展示重启一遍。
    """
    displaying = session.displaying or {}
    return {
        "displaySeq": displaying.get("seq", 0),
        "sentences": displaying.get("spans", []),
    }


async def _show_staged(session: RoomSession) -> None:
    """把暂存内容推给页面展示（等待 display_started 提交）。"""
    if session.staged is None or session.displaying is not None:
        return
    staged = session.staged
    _begin_display(
        session,
        staged["role_id"],
        staged["text"],
        user_speech=False,
        # AI 选人结果（F-03）：随展示提交传给引擎，提交时再校验
        next_choice=staged.get("next_choice"),
    )
    session.displaying_committed = False
    await session.broadcast(
        {
            "type": "display_command",
            "roleId": staged["role_id"],
            "text": staged["text"],
            "resumeFrom": 0,
            # F-02 #3：committed=False 表示这是「等待提交」的 AI 发言，
            # 页面上报展示开始时才提交
            "committed": False,
            "userSpeech": False,
            **_display_markers(session),
            "gameId": session.game_id,
        }
    )
    # 首句随展示开始合成推送（9.2）；用户当值/未配置合成连接时为空操作
    _kick_tts(session)


async def _cmd_display_started(session: RoomSession) -> None:
    """展示开始 = 提交点（计划 5.2.4）。

    F-02 #3：是否提交由展示指令上的明确标记决定（displaying_committed）——
    用户发言的展示在提交时已标记为已提交，这里直接跳过，不靠角色推断，
    避免把展示期间预生成的下一位暂存发言误提交。
    """
    if session.displaying is None or session.displaying_committed:
        return
    displaying = session.displaying
    if session.staged is None or session.staged["role_id"] != displaying["role_id"]:
        return  # 重启恢复的展示：已提交过，不重复扣额度
    if session.engine.status == "running" and session.engine.actor != displaying["role_id"]:
        # 行动权已不在这位角色手里（跳过/切阶段后残留的暂存）：提交会记到当前
        # 行动者头上，所以不提交，残留的暂存一并作废
        session.staged = None
        return
    events = session.engine.submit_speech(
        displaying["text"], next_choice=displaying.get("next_choice")
    )
    session.displaying_committed = True
    session.staged = None
    session.persist(events)
    await session.broadcast_events(events)
    session.memory.commit_events(events)
    await session.broadcast({"type": "game_update", **_snapshot_payload(session)})
    await _pregenerate_next(session)


async def _pregenerate_next(session: RoomSession) -> None:
    """展示期间预生成再下一位（只预生成一条；用户当值不预生成）。"""
    engine = session.engine
    if engine.status != "running" or engine.waiting_hosting or engine.pending_pick:
        return
    actor = engine.current_actor()
    if actor is None or engine.controller_of_actor() == "user":
        return
    if session.staged is not None or session.generate_task is not None:
        return  # 下一条不抢占
    session.generate_role = actor
    session.generate_task = asyncio.create_task(_generate_task(session, actor))


async def _cmd_display_ended(session: RoomSession) -> None:
    _cancel_display_fallback(session)  # 页面已上报：兜底计时作废（F-02）
    session.displaying = None
    session.displaying_committed = False
    await _advance_pipeline(session)
    if session.staged is not None and session.displaying is None:
        await _show_staged(session)


async def _void_uncommitted_speech(session: RoomSession) -> None:
    """行动权即将被跳过或切阶段改掉时，作废还没提交的发言（F-19）。

    暂存的发言直接丢弃；在途生成取消并等它收尾——不等的话流水线会以为还有
    生成在跑，不给新行动者起生成。已经开始展示但还没提交的那句留在页面上
    说完，提交点不会再提交它（与接管一致：开了口的说完，没开口的作废）。
    """
    session.staged = None
    task = session.generate_task
    if task is None:
        return
    task.cancel()
    results = await asyncio.gather(task, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            logger.warning("[room] 作废在途发言时，生成任务异常退出：%r", result)


async def _cmd_takeover(session: RoomSession, role_id: str) -> None:
    """用户接管（计划 6）：正在发言的这句说完才生效，未开口的暂存发言作废。"""
    events = session.engine.take_over(role_id)
    if not events:
        return  # 已在用户手里
    # 该角色未开口的暂存发言作废（正在展示的由 display_started 提交，不受影响）
    if (
        session.staged is not None
        and session.staged["role_id"] == role_id
        and (session.displaying is None or session.displaying["role_id"] != role_id)
    ):
        session.staged = None
    # 取消该角色的在途生成
    if session.generate_role == role_id and session.generate_task is not None:
        session.generate_task.cancel()
    session.persist(events)
    await session.broadcast_events(events)
    # 待选期间接管了别的角色：上一位发言者不再由用户控制 → 立即规则代选（F-04 #9）
    if session.engine.pending_pick:
        await _resolve_pending_choice(session, None)
        return
    await session.broadcast({"type": "game_update", **_snapshot_payload(session)})


async def _cmd_release(session: RoomSession, role_id: str) -> None:
    """交还角色给 AI：若正轮到该角色且流水线空闲，立即恢复生成（计划 6）。"""
    events = session.engine.release(role_id)
    session.persist(events)
    await session.broadcast_events(events)
    # 待选期间交还上一位发言者：立即规则代选（F-04 #9）
    if session.engine.pending_pick:
        await _resolve_pending_choice(session, None)
        return
    await session.broadcast({"type": "game_update", **_snapshot_payload(session)})
    if (
        session.engine.status == "running"
        and session.engine.current_actor() == role_id
        and session.staged is None
        and session.generate_task is None
        and session.displaying is None
        and not session.engine.waiting_hosting
    ):
        await _advance_pipeline(session)


async def _cmd_submit_speech(session: RoomSession, message: dict[str, Any]) -> None:
    """用户以角色身份提交发言（文字接管 / 用户当值；语音识别文本走同一路径）。"""
    engine = session.engine
    text = str(message.get("text", "")).strip()
    if not text:
        return
    actor = engine.current_actor()
    if actor is None or actor == "conductor" or engine.controller_of(actor) != "user":
        raise EngineError("当前行动者不由用户控制，不能代为提交")
    next_choice = message.get("nextChoice") or None
    is_free = engine.stage_action() is not None and engine.stage_action().kind == "free"
    # 用户自由辩论发言且没有现成选择：暂缓流转，进入待选（F-04）
    defer = bool(is_free and not next_choice and engine.next_choice is None)
    events = engine.submit_speech(text, next_choice=next_choice, defer_free_advance=defer)
    session.persist(events)
    await session.broadcast_events(events)
    session.memory.commit_events(events)
    if engine.pending_pick:
        # 进入待选：启动 15 秒倒计时（计时到期规则代选）
        _arm_pending_timer(session)
    await session.broadcast({"type": "game_update", **_snapshot_payload(session)})
    await _advance_pipeline(session)
    # F-02：用户发言提交成功后，为该角色下发纯文字展示指令（已提交内容，不合成语音）
    speech_events = [e for e in events if e.type == "speech"]
    if speech_events:
        shown = str(speech_events[0].payload.get("text", ""))
        _cancel_display_fallback(session)
        _begin_display(session, actor, shown, user_speech=True)
        # 已提交的内容：展示开始上报不得再次提交（判定依据是明确标记，不再猜角色）
        session.displaying_committed = True
        await session.broadcast(
            {
                "type": "display_command",
                "roleId": actor,
                "text": shown,
                "resumeFrom": 0,
                "committed": True,
                "userSpeech": True,
                **_display_markers(session),
                "gameId": session.game_id,
            }
        )
        _arm_display_fallback(session)


async def propose_pending(
    session: RoomSession, kind: str, payload: dict[str, Any], summary: str
) -> str:
    """生成一张待确认卡片并广播（裁决/保存预设/结束/删除共用，计划 9.4）。"""
    pending_id = f"pending-{uuid.uuid4().hex[:12]}"
    game_store.save_pending(pending_id, session.game_id, kind, payload)
    await session.broadcast(
        {
            "type": "conductor_event",
            "kind": "pending",
            "pending": {
                "id": pending_id,
                "kind": kind,
                "payload": payload,
                "summary": summary,
            },
            "gameId": session.game_id,
        }
    )
    return pending_id


async def _trigger_verdict(session: RoomSession) -> None:
    """裁决阶段：指挥家提案（重试内建）→ 待确认卡片。"""
    engine = session.engine
    if engine.verdict and engine.verdict.status == "proposed":
        return  # 已有待确认
    result = await propose_verdict_with_llm(session)
    if result is None:
        # 裁决失败：对局暂停等待用户（计划 5.4：无系统代判）
        event = engine.pause("error")
        session.persist([event])
        await session.broadcast_events([event])
        await session.broadcast(
            {
                "type": "error",
                "detail": "裁决生成失败，请让指挥家重新裁决，或直接告诉指挥家你的判断",
                "gameId": session.game_id,
            }
        )
        return
    winner, reason = result
    event = engine.propose_verdict(winner, reason)
    pending_id = f"pending-{uuid.uuid4().hex[:12]}"
    game_store.save_pending(
        pending_id,
        session.game_id,
        "verdict",
        {"winner": winner, "reason": reason},
    )
    session.persist([event])
    await session.broadcast_events([event])
    await session.broadcast(
        {
            "type": "conductor_event",
            "kind": "pending",
            "pending": {
                "id": pending_id,
                "kind": "verdict",
                "payload": {"winner": winner, "reason": reason},
            },
            "gameId": session.game_id,
        }
    )


async def announce_verdict(session: RoomSession) -> list[GameEvent]:
    """宣布结果（F-19）：主持宣布 → 对局结束。

    用户点同意后的自动宣布与指挥家「宣布结果」工具共用这一段逻辑。
    """
    engine = session.engine
    winner = (engine.verdict.winner if engine.verdict else "") or ""
    winner_name = next((f.name for f in engine.rules.factions if f.id == winner), winner)
    announcement = await run_hosting_turn(session, "verdict_announce") or (
        f"经过激烈交锋，本场比赛的胜方是：{winner_name}。"
    )
    events = engine.declare_result(announcement)
    session.persist(events)
    await session.broadcast_events(events)
    await session.broadcast({"type": "game_update", **_snapshot_payload(session)})
    return events


def _conductor_targets(session: RoomSession) -> list[RoomSession]:
    """指挥家事件的投递目标：本房间 + 切换后的当前对局（创建/切换后回复不丢）。"""
    targets = [session]
    hub = getattr(session, "hub", None)
    if hub is not None:
        current_id = game_store.get_current_game_id()
        if current_id and current_id != session.game_id:
            other = hub.get_session(current_id)
            if other is not None:
                targets.append(other)
    return targets


async def _conductor_emit(session: RoomSession, message: dict[str, Any]) -> None:
    for target in _conductor_targets(session):
        await target.broadcast({**message, "gameId": target.game_id})


def _brief(value: Any, limit: int = 160) -> str:
    """工作记录单行摘要（完整结果仍回灌给模型/持久化）。"""
    s = " ".join(str(value or "").split())
    return s if len(s) <= limit else s[:limit] + "…"


async def _cmd_resolve_pending(
    session: RoomSession, message: dict[str, Any], websocket: WebSocket | None = None
) -> None:
    """确认卡片回复：裁决 / 工具调用（阶段 10 统一）/ 旧卡片兼容。

    已同意的工具执行转交后台（F-14）：卡片立刻消失、工作记录立刻写「已受理」，
    执行结果稍后由后台写入；忙碌期间收到的「同意」拒绝并提示（卡片留在原处），
    「不同意」只记录意见、照常可用。
    """
    from .conductor_tools import (
        PENDING_DELETE_GAME,
        PENDING_END_GAME,
        PENDING_PRESET_SAVE,
        PENDING_TOOL_CALL,
        PENDING_VERDICT,
    )

    engine = session.engine
    approved = bool(message.get("approved"))
    note = str(message.get("note") or "")
    pending_id = str(message.get("pendingId", ""))
    row = game_store.load_pending(pending_id)
    if (
        websocket is not None
        and approved
        and session.conductor_busy
        and (row or {}).get("kind") == PENDING_TOOL_CALL
    ):
        await websocket.send_text(
            json.dumps(
                {
                    "type": "error",
                    "detail": "指挥家正在处理，请稍候",
                    "gameId": session.game_id,
                },
                ensure_ascii=False,
            )
        )
        return
    row = game_store.resolve_pending(pending_id, "resolved", note or None)
    payload = (row or {}).get("payload") or {}
    kind = (row or {}).get("kind") or PENDING_VERDICT

    async def work(line: str) -> None:
        # 指挥家对话是全局的（game_id 为空），切换对局后仍能在抽屉里看到
        game_store.append_conductor_chat("tool", line)
        await _conductor_emit(session, {"type": "conductor_event", "kind": "work", "text": line})

    if kind == PENDING_TOOL_CALL:
        # 计划 6.4：同意后按卡片里记录的原始调用（工具名 + 参数原样）直接执行，
        # 不经过模型重发；不同意则记录意见、不执行。
        # F-14：执行转交后台——卡片立刻消失、记录立刻更新、工作记录立刻写「已受理」，
        # 执行结果稍后由后台写入；期间「暂停」等房间命令照常即时生效。
        tool_name = str(payload.get("tool") or "")
        args_raw = payload.get("args") or {}
        summary = str(payload.get("summary") or tool_name)
        if not approved:
            suffix = f"（意见：{note}）" if note else ""
            await work(f"⚠️ 用户不同意执行「{summary}」，未执行{suffix}")
            # 意见回到指挥家下一轮上下文（计划 6.4）
            game_store.append_conductor_chat(
                "user",
                f"（确认卡片）我不同意「{summary}」。" + (f"意见：{note}" if note else ""),
            )
        elif session.hub is None:
            await work("⚠️ 房间未就绪，无法执行已确认的操作")
        else:
            await work(f"✅ 已受理「{summary}」，开始执行")

            async def execute() -> None:
                from .conductor_tools import build_conductor_tools

                tools, _schemas = build_conductor_tools(session, session.hub, authorized=True)
                tool = tools.get(tool_name)
                if tool is None:
                    await work(f"⚠️ 未知工具：{tool_name}")
                    return
                try:
                    args_obj = tool.args_schema.model_validate(args_raw)
                    result = await tool.run(args_obj)
                    await work(f"✅ 已执行「{summary}」：{_brief(result)}")
                except Exception as e:  # noqa: BLE001 - 如实写进工作记录，不抛未捕获异常
                    await work(f"⚠️ 执行「{summary}」失败：{e}")

            _start_conductor_job(session, execute)
    elif kind == PENDING_VERDICT:
        events = engine.resolve_verdict(approved, note)
        session.persist(events)
        await session.broadcast_events(events)
        if approved:
            # 同意 → 主持宣布 → 结束（计划 5.4；与 declare_result 工具共用一段逻辑）
            await announce_verdict(session)
        else:
            # 不同意 → 带意见重新裁决
            await session.broadcast({"type": "game_update", **_snapshot_payload(session)})
            result = await propose_verdict_with_llm(session, user_note=note)
            if result is not None:
                winner, reason = result
                event = engine.propose_verdict(winner, reason)
                session.persist([event])
                await session.broadcast_events([event])
                await propose_pending(
                    session,
                    PENDING_VERDICT,
                    {"winner": winner, "reason": reason},
                    f"裁决：胜方 {winner}",
                )
    elif kind == PENDING_PRESET_SAVE:
        preset = payload.get("preset") or {}
        if approved and preset.get("id"):
            library_store.save_preset(preset)
            session.persist()
            await work(f"✅ 玩法预设已保存：{preset.get('name')}（{preset.get('id')}）")
        else:
            await work(f"⚠️ 用户不同意保存预设「{preset.get('name', '')}」，未入库")
    elif kind == PENDING_END_GAME:
        if approved:
            event = engine.end("user_request")
            _cancel_pending_timer(session)
            session.persist([event])
            await session.broadcast_events([event])
            await work("✅ 对局已按用户要求结束")
        else:
            await work("⚠️ 用户不同意结束对局")
    elif kind == PENDING_DELETE_GAME:
        game_id = str(payload.get("gameId", ""))
        if approved:
            ok, reason = game_store.delete_game(game_id)
            if ok:
                hub = session.hub
                if hub is not None:
                    hub.sessions.pop(game_id, None)
                await work(f"✅ 对局已删除：{payload.get('name') or game_id}")
            else:
                await work(f"⚠️ 删除失败：{reason}")
        else:
            await work(f"⚠️ 用户不同意删除对局 {payload.get('name') or game_id}")
    await session.broadcast({"type": "game_update", **_snapshot_payload(session)})


CONDUCTOR_SYSTEM_PROMPT = (
    "你是「AI 陪玩小屋」的指挥家（主持人）。你只主持与裁决，不参赛；"
    "同时负责按用户的想法创建、保存和管理玩法与对局。\n\n"
    "工作方式（工具使用纪律）：\n"
    "- 用户想创建新玩法/调整规则时：先 read_guide 读指南，再写规则包，"
    "用 validate_rules 校验；有错误按提示修正后重试，未通过校验绝不能创建对局。\n"
    "- 用户提到现有玩法时：list_presets / get_preset 读取，可在其基础上微调；"
    "修改/删除玩法预设用 update_preset / delete_preset（内置预设同样可改可删）。\n"
    "- 角色：list_characters 查看（含当前对局的临时角色）。"
    "想给本局加角色用 create_temp_character，它只写入本局阵容、不进角色库；"
    "要把角色保存进角色库必须走 save_character_preset（总是出确认卡片）；"
    "修改/删除角色预设用 update_character_preset / delete_character_preset。\n"
    "- 创建对局：create_game（现有预设）或 create_game_from_rules（自定义规则包，"
    "可用 tempCharacters 一并带入临时角色）——都会生成「待开始」对局并切换为当前对局。\n"
    "- 保存玩法预设必须调用 save_preset，它会生成确认卡片，用户同意才入库；"
    "有当前对局时阵容/背景/辩题取当前对局的。\n"
    "- 对局干预：生成出错暂停后可用 retry_failed_action 重试；"
    "跳过某个行动用 skip_current_action；切换阶段用 switch_stage"
    "（等待主持时直接切，提前或跳转须用户要求，不能回退）。\n"
    "- 裁决：提出裁决用 propose_verdict（只生成待确认卡片）；"
    "用户同意后才能用 declare_result 宣布并结束对局。\n"
    "- 给角色换模型/音色用 set_role_model / set_role_voice：默认只改当前对局，"
    "写回角色预设会出确认卡片。\n"
    "- 主持发言用 host_speech：公开或定向给某个角色；发言进入角色记忆。"
    "编排指示用 set_directive：只影响角色后续发言，不进入长期记忆；"
    "撤销用 clear_directive。两者不要混用。\n"
    "- 编排序可按时效结束：actions（若干次行动）/ stage（到本阶段结束）/ "
    "event（到指定事件）/ manual（手动撤销）。\n"
    "- 生图：generate_character_portrait（角色立绘，透明背景，只用于当前对局）/ "
    "generate_background（小屋背景并应用）；只在用户要求时调用。\n"
    "- 写入类工具必须传 basis：用户明确要求时填 user，你自行提出时填 conductor。"
    "系统按权限级别执行：直接执行，或先生成确认卡片；你无法绕过。\n"
    "- 开始/暂停/继续直接执行；结束进行中的对局、删除对局须用户要求；"
    "再来一局用 rematch；切换对局用 switch_game（原进行中的对局会自动暂停）。\n"
    "- 查询服务用 list_services（不含密钥）、音色用 list_voices；"
    "任何工具都不会返回密钥，也不要向用户索要密钥。\n"
    "- 工具返回的是真实执行结果：如实向用户汇报成功或失败原因，不要编造。\n\n"
    "回复要求：口语化、简短（一到三句），不要贴大段 JSON，不要输出任何密钥或内部配置。"
)


CONDUCTOR_RECENT_KEEP = 20  # 摘要之外保留的近期原文条数


def _conductor_window() -> tuple[int, float]:
    """压缩窗口取默认文字连接的上下文窗口与压缩比；没填用 256K / 80%（F-21）。"""
    try:
        record = provider_store.default_connection("text")
    except Exception:  # noqa: BLE001
        record = None
    if record is None:
        return 256_000, 0.8
    window = int(record.get("contextWindow") or 0) or 256_000
    try:
        ratio = float(record.get("compressionRatio") or 0)
    except (TypeError, ValueError):
        ratio = 0.0
    if not 0 < ratio <= 1:
        ratio = 0.8
    return window, ratio


def _conductor_history(game_id: str, limit: int = CONDUCTOR_RECENT_KEEP) -> list[Any]:
    """近期指挥家工作对话还原成消息（同步版，不做压缩；测试与兜底用）。"""
    from langchain_core.messages import AIMessage, HumanMessage

    chats = game_store.load_conductor_chats(game_id)
    messages: list[Any] = []
    for chat in chats[-limit:]:
        role = chat.get("role")
        content = str(chat.get("content", ""))
        if role == "user":
            messages.append(HumanMessage(content=content))
        elif role == "conductor":
            messages.append(AIMessage(content=content))
    return messages


async def _compress_conductor_history(game_id: str) -> list[Any]:
    """按窗口压缩指挥家工作对话（F-21）：摘要 + 最近 20 条原文。

    - 窗口与阈值取默认文字连接；用量沿用角色记忆的保守估算（按字符估算）；
    - 达到阈值时把「最近 20 条之前」的对话压成一段摘要（保留当前任务、
      已确认事项、用户偏好），摘要作为带特殊标记的记录落库、每次覆盖；
    - 摘要失败不中断回合，沿用未压缩的历史。
    """
    from langchain_core.messages import AIMessage, HumanMessage

    chats = game_store.load_conductor_chats(game_id)
    older = chats[:-CONDUCTOR_RECENT_KEEP]
    recent = chats[-CONDUCTOR_RECENT_KEEP:]
    summary_text = game_store.load_conductor_summary()

    window, ratio = _conductor_window()
    # 保守估算：整份上下文（摘要 + 更早 + 近期原文）按字符数计（无真实 usage 锚点）
    estimate = len(summary_text) + sum(len(str(c.get("content", ""))) for c in chats)
    compressed = False
    if older and estimate >= window * ratio:
        transcript = "\n".join(
            f"{'用户' if c.get('role') == 'user' else '指挥家'}：{c.get('content', '')}"
            for c in older
        )
        try:
            llm = _default_llm()
            text, _usage = await llm(
                [
                    {
                        "role": "system",
                        "content": (
                            "你是辩论赛主持人的助手。请把下面这段主持人此前的对话记录压缩成"
                            "一份供主持人自己回看的工作摘要：必须保留当前正在进行的任务、"
                            "用户已确认的事项与决定、用户的偏好与要求，其余寒暄与过程细节"
                            "可以省略。直接输出摘要正文。"
                        ),
                    },
                    {"role": "user", "content": transcript},
                ],
                0.2,
                512,
                "off",
            )
            digest = text.strip()
            if digest:
                game_store.save_conductor_summary(digest)
                summary_text = digest
                compressed = True
        except Exception as e:  # noqa: BLE001 - 摘要失败沿用未压缩历史
            logger.warning("[room] 指挥家对话压缩失败，沿用未压缩历史：%s", e)

    messages: list[Any] = []
    if summary_text:
        from langchain_core.messages import SystemMessage

        messages.append(SystemMessage(content=f"（此前工作对话的摘要）{summary_text}"))
    # 压缩成功：摘要 + 最近 20 条原文（F-21 #3）；失败：沿用未压缩的全部历史
    body = recent if compressed else chats
    for chat in body:
        role = chat.get("role")
        content = str(chat.get("content", ""))
        if role == "user":
            messages.append(HumanMessage(content=content))
        elif role == "conductor":
            messages.append(AIMessage(content=content))
    return messages


def _conductor_context_note(session: RoomSession) -> str:
    engine = session.engine
    current = game_store.get_current_game_id()
    return (
        f"\n\n当前对局面板：{session.game_id}（{session.preset_name or '未命名'}），"
        f"状态 {engine.status}，阶段 {engine.stage().name if engine.stage() else '未开始'}；"
        f"数据库中的当前对局是 {current or '无'}。"
    )


def _final_assistant_text(messages: list[Any]) -> str:
    """取循环结束时最后一条无工具调用的助手消息。"""
    from langchain_core.messages import AIMessage

    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and not getattr(msg, "tool_calls", None):
            content = msg.content
            if isinstance(content, str):
                return content.strip()
            if isinstance(content, list):
                return "".join(
                    str(p.get("text", "")) for p in content if isinstance(p, dict)
                ).strip()
    return ""


async def _cmd_conductor_chat(
    session: RoomSession, text: str, websocket: WebSocket | None = None
) -> None:
    """指挥家通道（计划 9 / F-14）：回合转交后台，房间消息循环立即返回。"""
    text = text.strip()
    if not text:
        return
    game_store.append_conductor_chat("user", text)
    await _conductor_emit(
        session, {"type": "conductor_event", "kind": "user_message", "text": text}
    )
    if session.conductor_busy:
        # RQ-1 不排队：忙碌期间不接受新指令（页面会禁用输入框；这是直接发消息的提示）
        await _conductor_emit(
            session,
            {
                "type": "conductor_event",
                "kind": "reply",
                "text": "（我还在处理上一条指令，请稍等）",
            },
        )
        return

    async def job() -> None:
        await _run_conductor_agent(session, text)

    _start_conductor_job(session, job)


async def _conductor_query(**kwargs: Any) -> list[Any]:
    """Agent 循环入口（独立函数便于测试注入）。"""
    from ..agent.query import run_agent_query

    return await run_agent_query(**kwargs)


async def _run_conductor_agent(session: RoomSession, text: str) -> None:
    from langchain_core.messages import HumanMessage, SystemMessage

    from .conductor_tools import build_conductor_tools

    hub = session.hub
    provider = provider_store.get_default_provider()
    if hub is None or provider is None:
        reply = "（没有配置默认文字连接，或房间未就绪，我暂时无法工作）"
        game_store.append_conductor_chat("conductor", reply)
        await _conductor_emit(session, {"type": "conductor_event", "kind": "reply", "text": reply})
        return

    tools, schemas = build_conductor_tools(session, hub)
    messages = (
        [SystemMessage(content=CONDUCTOR_SYSTEM_PROMPT + _conductor_context_note(session))]
        + await _compress_conductor_history(session.game_id)
        + [HumanMessage(content=text)]
    )

    work_tasks: list[asyncio.Future] = []

    def _append_work(line: str) -> None:
        game_store.append_conductor_chat("tool", line)
        try:
            work_tasks.append(
                asyncio.ensure_future(
                    _conductor_emit(
                        session,
                        {"type": "conductor_event", "kind": "work", "text": line},
                    )
                )
            )
        except RuntimeError:
            pass  # 事件循环收尾阶段丢弃（不影响持久化）

    def on_event(event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "tool_call":
            _append_work(f"🔧 调用 {event['name']}：{_brief(event.get('summary'))}")
        elif kind == "tool_result":
            mark = "✅" if event.get("ok") else "⚠️"
            _append_work(f"{mark} {event['name']}：{_brief(event.get('summary'))}")

    final_messages: list[Any] = []
    try:
        final_messages = await _conductor_query(
            messages=messages,
            provider=provider,
            thinking="off",
            on_event=on_event,
            abort=None,
            tools=tools,
            tool_schemas=schemas,
        )
        reply = _final_assistant_text(final_messages) or "（处理完了，但没来得及总结）"
    except Exception as e:  # noqa: BLE001
        reply = f"（指挥家执行出错：{e}）"
    # 工具工作记录先于最终回复送达（广播任务按序冲刷）
    if work_tasks:
        await asyncio.gather(*work_tasks, return_exceptions=True)
    game_store.append_conductor_chat("conductor", reply)
    await _conductor_emit(session, {"type": "conductor_event", "kind": "reply", "text": reply})


# RoomSession.hub 反向引用（resume 路径找 hub）
def _attach_hub(hub: RoomHub, session: RoomSession) -> None:
    session.hub = hub  # type: ignore[attr-defined]
