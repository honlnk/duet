"""指挥家工具（阶段 9：自由创建与对局管理）。

工具经 AgentRuntime 绑定给指挥家模型（build_conductor_tools），每个工具：
- args_schema：pydantic 参数模型（同时生成 JSON Schema 供 bind_tools）；
- run(args)：执行并返回给模型的可读结果（真实结果原样回灌，错误也回灌自纠）；
- summarize(args)：工作记录里的一句话摘要（不含敏感信息）；
- is_write：是否修改状态（工作记录标记）。

确认卡片类操作（保存预设/结束对局/删除对局）不直接执行：
经 ctx.propose 生成待确认卡片，用户同意后由房间的 resolve_pending 分派执行。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from ..ai import voices as voices_lib
from ..engine.guide import generate_guide
from ..engine.model import parse_rule_package
from ..engine.validate import validate_rule_package
from ..store import games as game_store
from ..store import library as library_store

if TYPE_CHECKING:
    from .room import RoomHub, RoomSession

# 确认卡片种类
PENDING_PRESET_SAVE = "preset_save"
PENDING_END_GAME = "end_game"
PENDING_DELETE_GAME = "delete_game"
PENDING_VERDICT = "verdict"


@dataclass
class ConductorContext:
    """工具执行上下文：当前房间 + 提案回调。"""

    session: RoomSession
    hub: RoomHub

    async def propose(self, kind: str, payload: dict[str, Any], summary: str) -> str:
        """生成待确认卡片并广播，返回给模型的结果文本。"""
        from .room import propose_pending

        pending_id = await propose_pending(self.session, kind, payload, summary)
        return f"已提交确认卡片（{summary}），等待用户同意，待确认编号 {pending_id}。"


class EmptyArgs(BaseModel):
    """无参数工具。"""


class _Tool:
    name = ""
    description = ""
    is_write = False
    args_schema: type[BaseModel] = EmptyArgs

    def __init__(self, ctx: ConductorContext) -> None:
        self.ctx = ctx

    def summarize(self, args: BaseModel) -> str:  # noqa: ARG002
        return self.description.split("。")[0]

    async def run(self, args: BaseModel) -> str:
        raise NotImplementedError


# ----------------------------- 只读工具 -----------------------------


class ReadGuideArgs(BaseModel):
    pass


class ReadGuideTool(_Tool):
    name = "read_guide"
    description = (
        "读取规则包写作指南：格式版本、字段、阶段/行动/条件语法、校验要点。写规则包之前必须先读。"
    )

    async def run(self, args: ReadGuideArgs) -> str:  # noqa: ARG002
        return generate_guide()


class ListPresetsArgs(BaseModel):
    pass


class ListPresetsTool(_Tool):
    name = "list_presets"
    description = "列出玩法预设（id、名称、简介、辩题、规则版本）。"

    async def run(self, args: ListPresetsArgs) -> str:  # noqa: ARG002
        presets = library_store.list_presets()
        if not presets:
            return "玩法预设库为空。"
        lines = []
        for p in presets:
            intro = str(p.get("intro", ""))[:60]
            lines.append(
                f"- {p.get('id')}：{p.get('name')}｜辩题：{p.get('topic', '')}｜简介：{intro}"
            )
        return "\n".join(lines)


class GetPresetArgs(BaseModel):
    presetId: str = Field(description="玩法预设 id")


class GetPresetTool(_Tool):
    name = "get_preset"
    description = "读取一个玩法预设的完整内容（含规则包 JSON 与阵容），供微调。"
    args_schema = GetPresetArgs

    async def run(self, args: GetPresetArgs) -> str:
        preset = library_store.get_preset(args.presetId)
        if preset is None:
            return f"玩法预设不存在：{args.presetId}"
        import json

        return json.dumps(preset, ensure_ascii=False, indent=1)[:12000]


class ListCharactersArgs(BaseModel):
    pass


class ListCharactersTool(_Tool):
    name = "list_characters"
    description = "列出角色库（slot、名称、风格、素材 id）。创建对局时凭 slot 绑定角色。"

    async def run(self, args: ListCharactersArgs) -> str:  # noqa: ARG002
        chars = library_store.list_characters()
        lines = []
        for c in chars:
            style = str(c.get("style", ""))[:50]
            lines.append(
                f"- slot={c.get('slot')}｜{c.get('name')}｜{style}｜素材 {c.get('materialId', '')}"
            )
        return "\n".join(lines) if lines else "角色库为空。"


class ValidateRulesArgs(BaseModel):
    rulesPackage: dict[str, Any] = Field(description="完整的规则包 JSON（duet-rules-v1）")


class ValidateRulesTool(_Tool):
    name = "validate_rules"
    description = (
        "校验规则包。返回通过或错误清单；有错误时按提示修正后再试。未通过校验不能创建对局。"
    )

    args_schema = ValidateRulesArgs

    async def run(self, args: ValidateRulesArgs) -> str:
        errors = validate_rule_package(args.rulesPackage)
        if errors:
            return "校验未通过：\n" + "\n".join(f"{i + 1}. {e}" for i, e in enumerate(errors))
        return "校验通过：规则包格式合法，可以创建对局或保存为预设。"


class ListGamesArgs(BaseModel):
    pass


class ListGamesTool(_Tool):
    name = "list_games"
    description = "列出对局（id、名称、状态、胜方、是否当前）。"

    async def run(self, args: ListGamesArgs) -> str:  # noqa: ARG002
        games = game_store.list_games()
        if not games:
            return "还没有任何对局。"
        status_text = {
            "pending": "待开始",
            "running": "进行中",
            "paused": "已暂停",
            "ended": "已结束",
        }
        lines = [
            f"- {g['id']}：{g['name']}｜{status_text.get(g['status'], g['status'])}"
            f"{'｜当前' if g.get('current') else ''}"
            f"{'｜胜方 ' + str(g['winner']) if g.get('winner') else ''}"
            for g in games
        ]
        return "\n".join(lines)


# ----------------------------- 创建类工具 -----------------------------


class CreateCharacterArgs(BaseModel):
    name: str = Field(description="角色名")
    style: str = Field(description="性格与说话风格（一到两句）")
    faction: str = Field(default="pro", description="所属阵营：pro / con")


class CreateCharacterTool(_Tool):
    name = "create_character"
    description = "在角色库新建一个角色（名称、风格、阵营），供玩法阵容使用。"
    is_write = True
    args_schema = CreateCharacterArgs

    def summarize(self, args: CreateCharacterArgs) -> str:
        return f"新建角色「{args.name}」"

    async def run(self, args: CreateCharacterArgs) -> str:
        faction = args.faction if args.faction in ("pro", "con") else "pro"
        char_id = f"char-{uuid.uuid4().hex[:8]}"
        # 分配该阵营下一个空闲 slot（pro-1..pro-8）
        used = {c.get("slot") for c in library_store.list_characters()}
        slot = next(
            (f"{faction}-{i}" for i in range(1, 9) if f"{faction}-{i}" not in used),
            f"{faction}-{len(used) + 1}",
        )
        portrait = "portrait-zheng1" if faction == "pro" else "portrait-fan1"
        character = {
            "id": char_id,
            "slot": slot,
            "name": args.name,
            "style": args.style,
            "voices": {
                "3.0": voices_lib.default_voice_id("3.0"),
                "2.0": voices_lib.default_voice_id("2.0"),
            },
            "materialId": portrait,
        }
        library_store.save_character(character)
        return f"角色已创建：{slot}「{args.name}」（id {char_id}）。"


class CreateGameArgs(BaseModel):
    presetId: str = Field(description="玩法预设 id（见 list_presets）")


class CreateGameTool(_Tool):
    name = "create_game"
    description = "用现有玩法预设创建一个待开始对局（自动切换为当前对局）。"
    is_write = True
    args_schema = CreateGameArgs

    def summarize(self, args: CreateGameArgs) -> str:
        return f"从预设 {args.presetId} 创建对局"

    async def run(self, args: CreateGameArgs) -> str:
        try:
            game_id = self.ctx.hub.create_game(args.presetId)
        except ValueError as e:
            return f"创建失败：{e}"
        await self.ctx.session.broadcast(
            {"type": "game_changed", "gameId": game_id, "gameIdFrom": self.ctx.session.game_id}
        )
        return f"已创建待开始对局 {game_id} 并切换为当前对局。"


class CreateGameFromRulesArgs(BaseModel):
    name: str = Field(description="对局名称（会显示在对局列表）")
    topic: str = Field(default="", description="辩题或主题（一段话）")
    rulesPackage: dict[str, Any] = Field(description="完整规则包 JSON（先经 validate_rules）")


class CreateGameFromRulesTool(_Tool):
    name = "create_game_from_rules"
    description = (
        "用自定义规则包创建一个待开始对局（自动切换为当前对局）。"
        "规则包必须先通过 validate_rules；阵容按内置角色库自动绑定。"
    )
    is_write = True
    args_schema = CreateGameFromRulesArgs

    def summarize(self, args: CreateGameFromRulesArgs) -> str:
        return f"按自定义规则创建对局「{args.name}」"

    async def run(self, args: CreateGameFromRulesArgs) -> str:
        errors = validate_rule_package(args.rulesPackage)
        if errors:
            return "规则包未通过校验，不能创建对局：\n" + "\n".join(
                f"{i + 1}. {e}" for i, e in enumerate(errors)
            )
        parse_rule_package(args.rulesPackage)  # 双保险：能解析才继续
        try:
            game_id = self.ctx.hub.create_game_from_rules(
                args.rulesPackage, name=args.name, preset=args.name
            )
        except Exception as e:  # noqa: BLE001
            return f"创建失败：{e}"
        session = self.ctx.hub.get_session(game_id)
        if session is not None:
            session.topic = args.topic
            session.cast_voices = _default_cast_voices()
            session.persist()
        await self.ctx.session.broadcast(
            {"type": "game_changed", "gameId": game_id, "gameIdFrom": self.ctx.session.game_id}
        )
        return f"已创建待开始对局 {game_id}，辩题「{args.topic}」，并切换为当前对局。"


def _default_cast_voices() -> dict[str, dict[str, str]]:
    """自定义规则包：内置角色库按 slot 绑定（音色随角色）。"""
    return {
        str(c.get("slot")): {str(k): str(v) for k, v in (c.get("voices") or {}).items()}
        for c in library_store.list_characters()
        if c.get("slot") and isinstance(c.get("voices"), dict)
    }


class SavePresetArgs(BaseModel):
    name: str = Field(description="玩法预设名称")
    topic: str = Field(default="", description="默认辩题")
    rulesPackage: dict[str, Any] = Field(description="完整规则包 JSON（先经 validate_rules）")
    intro: str = Field(default="", description="一句话简介")


class SavePresetTool(_Tool):
    name = "save_preset"
    description = (
        "把规则包保存为玩法预设（需用户确认卡片同意后才会入库）。规则包必须先通过 validate_rules。"
    )
    is_write = True
    args_schema = SavePresetArgs

    def summarize(self, args: SavePresetArgs) -> str:
        return f"请求保存玩法预设「{args.name}」"

    async def run(self, args: SavePresetArgs) -> str:
        errors = validate_rule_package(args.rulesPackage)
        if errors:
            return "规则包未通过校验，不能保存为预设：\n" + "\n".join(
                f"{i + 1}. {e}" for i, e in enumerate(errors)
            )
        preset_id = f"preset-{uuid.uuid4().hex[:8]}"
        preset = {
            "id": preset_id,
            "name": args.name,
            "intro": args.intro or args.name,
            "topic": args.topic,
            "rulesPackage": args.rulesPackage,
            "cast": [
                {"slot": c.get("slot"), "characterId": c.get("id")}
                for c in library_store.list_characters()
            ],
            "scene": {"description": "默认舞台", "backgroundId": "background-room"},
        }
        return await self.ctx.propose(
            PENDING_PRESET_SAVE,
            {"preset": preset},
            f"保存玩法预设「{args.name}」",
        )


# ----------------------------- 对局控制类工具 -----------------------------


class StartGameArgs(BaseModel):
    gameId: str = Field(default="", description="对局 id；留空表示当前对局")


class StartGameTool(_Tool):
    name = "start_game"
    description = "开始一个待开始的对局（自动切换为当前对局；原进行中的对局自动暂停）。"
    is_write = True
    args_schema = StartGameArgs

    def summarize(self, args: StartGameArgs) -> str:
        return f"开始对局 {args.gameId or '当前对局'}"

    async def run(self, args: StartGameArgs) -> str:
        from .room import start_game_session

        game_id = args.gameId or game_store.get_current_game_id() or self.ctx.session.game_id
        session = self.ctx.hub.get_session(game_id)
        if session is None:
            return f"对局不存在：{game_id}"
        if session.engine.status != "pending":
            return f"对局状态为 {session.engine.status}，只有待开始的对局可以开始。"
        old = await start_game_session(self.ctx.hub, session)
        note = ""
        if old is not None:
            note = f"；原进行中的对局 {old.game_id} 已自动暂停"
        await self.ctx.session.broadcast(
            {"type": "game_changed", "gameId": game_id, "gameIdFrom": self.ctx.session.game_id}
        )
        return f"对局 {game_id} 已开始{note}。"


class PauseGameArgs(BaseModel):
    gameId: str = Field(default="", description="对局 id；留空表示当前对局")


class PauseGameTool(_Tool):
    name = "pause_game"
    description = "暂停当前进行中的对局。"
    is_write = True
    args_schema = PauseGameArgs

    def summarize(self, args: PauseGameArgs) -> str:
        return f"暂停对局 {args.gameId or '当前对局'}"

    async def run(self, args: PauseGameArgs) -> str:
        game_id = args.gameId or game_store.get_current_game_id() or self.ctx.session.game_id
        session = self.ctx.hub.get_session(game_id)
        if session is None:
            return f"对局不存在：{game_id}"
        if session.engine.status != "running":
            return f"对局状态为 {session.engine.status}，不在进行中。"
        event = session.engine.pause("user")
        session.persist([event])
        await session.broadcast_events([event])
        await session.broadcast({"type": "game_update", **_snap(session)})
        return f"对局 {game_id} 已暂停。"


class ResumeGameArgs(BaseModel):
    gameId: str = Field(default="", description="对局 id；留空表示当前对局")


class ResumeGameTool(_Tool):
    name = "resume_game"
    description = "继续一个已暂停的对局。"
    is_write = True
    args_schema = ResumeGameArgs

    def summarize(self, args: ResumeGameArgs) -> str:
        return f"继续对局 {args.gameId or '当前对局'}"

    async def run(self, args: ResumeGameArgs) -> str:
        from .room import resume_game_session

        game_id = args.gameId or game_store.get_current_game_id() or self.ctx.session.game_id
        session = self.ctx.hub.get_session(game_id)
        if session is None:
            return f"对局不存在：{game_id}"
        if session.engine.status != "paused":
            return f"对局状态为 {session.engine.status}，不在暂停中。"
        await resume_game_session(session)
        return f"对局 {game_id} 已继续。"


class EndGameArgs(BaseModel):
    reason: str = Field(default="用户要求结束", description="结束原因（一句）")


class EndGameTool(_Tool):
    name = "end_game"
    description = (
        "结束进行中/暂停中的对局（必须走用户确认卡片，用户同意后才结束）。"
        "仅在用户明确要求结束对局时调用；不要主动结束。"
    )
    is_write = True
    args_schema = EndGameArgs

    def summarize(self, args: EndGameArgs) -> str:
        return f"请求结束当前对局（{args.reason}）"

    async def run(self, args: EndGameArgs) -> str:
        status = self.ctx.session.engine.status
        if status not in ("running", "paused", "pending"):
            return f"对局状态为 {status}，不能结束。"
        return await self.ctx.propose(
            PENDING_END_GAME,
            {"gameId": self.ctx.session.game_id, "reason": args.reason},
            "结束当前对局",
        )


class DeleteGameArgs(BaseModel):
    gameId: str = Field(description="对局 id（须已结束）")


class DeleteGameTool(_Tool):
    name = "delete_game"
    description = (
        "删除一个已结束的对局（必须走用户确认卡片，用户同意后才删除）。"
        "只能删已结束的对局；仅在用户明确要求删除时调用。"
    )
    is_write = True
    args_schema = DeleteGameArgs

    def summarize(self, args: DeleteGameArgs) -> str:
        return f"请求删除对局 {args.gameId}"

    async def run(self, args: DeleteGameArgs) -> str:
        row = game_store.load_game(args.gameId)
        if row is None:
            return f"对局不存在：{args.gameId}"
        if row["status"] != "ended":
            return f"对局 {args.gameId} 状态为 {row['status']}，只能删除已结束的对局。"
        return await self.ctx.propose(
            PENDING_DELETE_GAME,
            {"gameId": args.gameId, "name": row["name"]},
            f"删除对局「{row['name']}」",
        )


class RematchArgs(BaseModel):
    pass


class RematchTool(_Tool):
    name = "rematch"
    description = "用当前对局的玩法再来一局（创建一个新的待开始对局并切换为当前）。"
    is_write = True

    def summarize(self, args: RematchArgs) -> str:  # noqa: ARG002
        return "再来一局"

    async def run(self, args: RematchArgs) -> str:  # noqa: ARG002
        current = game_store.get_current_game_id() or self.ctx.session.game_id
        try:
            new_id = self.ctx.hub.rematch(current)
        except ValueError as e:
            return f"再来一局失败：{e}"
        await self.ctx.session.broadcast(
            {"type": "game_changed", "gameId": new_id, "gameIdFrom": self.ctx.session.game_id}
        )
        return f"已创建新的待开始对局 {new_id} 并切换为当前对局。"


class SwitchGameArgs(BaseModel):
    gameId: str = Field(description="要对局 id")


class SwitchGameTool(_Tool):
    name = "switch_game"
    description = "切换当前对局（原进行中的对局自动暂停并说明）。"
    is_write = True
    args_schema = SwitchGameArgs

    def summarize(self, args: SwitchGameArgs) -> str:
        return f"切换当前对局到 {args.gameId}"

    async def run(self, args: SwitchGameArgs) -> str:
        row = game_store.load_game(args.gameId)
        if row is None:
            return f"对局不存在：{args.gameId}"
        old = self.ctx.hub.get_session(game_store.get_current_game_id() or "")
        self.ctx.hub.switch_current(args.gameId)
        note = ""
        if old is not None and old.game_id != args.gameId and old.engine.status == "paused":
            event = old.engine.events[-1] if old.engine.events else None
            if event is not None:
                await old.broadcast_events([event])
            await old.broadcast({"type": "game_update", **_snap(old)})
            note = f"；原对局 {old.game_id} 已自动暂停"
        await self.ctx.session.broadcast(
            {"type": "game_changed", "gameId": args.gameId, "gameIdFrom": self.ctx.session.game_id}
        )
        return f"已切换到对局 {args.gameId}{note}。"


def _snap(session: RoomSession) -> dict[str, Any]:
    from .room import _snapshot_payload

    return _snapshot_payload(session)


ALL_TOOL_CLASSES: list[type[_Tool]] = [
    ReadGuideTool,
    ListPresetsTool,
    GetPresetTool,
    ListCharactersTool,
    ValidateRulesTool,
    ListGamesTool,
    CreateCharacterTool,
    CreateGameTool,
    CreateGameFromRulesTool,
    SavePresetTool,
    StartGameTool,
    PauseGameTool,
    ResumeGameTool,
    EndGameTool,
    DeleteGameTool,
    RematchTool,
    SwitchGameTool,
]


def build_conductor_tools(
    session: RoomSession, hub: RoomHub
) -> tuple[dict[str, _Tool], list[dict[str, Any]]]:
    """构造工具映射与 bind_tools 用的 JSON Schema 列表。"""
    ctx = ConductorContext(session=session, hub=hub)
    tools: dict[str, _Tool] = {}
    schemas: list[dict[str, Any]] = []
    for cls in ALL_TOOL_CLASSES:
        tool = cls(ctx)
        tools[tool.name] = tool
        schema: dict[str, Any] = {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.args_schema.model_json_schema(),
            },
        }
        # pydantic 生成的 title 噪声去掉，模型看到的更干净
        params = schema["function"]["parameters"]
        params.pop("title", None)
        for prop in (params.get("properties") or {}).values():
            prop.pop("title", None)
        schemas.append(schema)
    return tools, schemas
