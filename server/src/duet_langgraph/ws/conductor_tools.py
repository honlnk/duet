"""指挥家工具（阶段 9 自由创建与对局管理，阶段 10 编排/授权/生图扩展）。

工具经 AgentRuntime 绑定给指挥家模型（build_conductor_tools），每个工具：
- args_schema：pydantic 参数模型（同时生成 JSON Schema 供 bind_tools）；
- _run(args)：真实执行并返回给模型的可读结果（错误也原样回灌自纠）；
- run(args)：统一的授权闸门——写入类工具按权限级别决定「直接执行 / 出确认卡片」；
- summarize(args)：工作记录里的一句话摘要（不含敏感信息）；
- is_write：是否修改状态（工作记录标记）。

授权规则（计划 6.4）：
- 写入类工具必须声明 basis：「用户明确要求」(user) 或「指挥家提出」(conductor)；
- 系统按工具权限级别强制：direct 直接执行；always 总是确认；ask 在 basis=conductor 时确认；
- 用户同意后由房间按卡片里记录的原始工具名与参数直接执行，不经过模型重发；
- 模型自纠重试仍会经过同一闸门，无法绕过。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

from ..ai import voices as voices_lib
from ..engine.guide import generate_guide
from ..engine.model import parse_rule_package
from ..engine.validate import validate_rule_package
from ..store import games as game_store
from ..store import library as library_store
from ..store import materials as material_store
from ..store import providers as provider_store

if TYPE_CHECKING:
    from .room import RoomHub, RoomSession

# 确认卡片种类
PENDING_PRESET_SAVE = "preset_save"  # 旧卡片兼容（新流程统一走 tool_call）
PENDING_END_GAME = "end_game"
PENDING_DELETE_GAME = "delete_game"
PENDING_VERDICT = "verdict"
PENDING_TOOL_CALL = "tool_call"

#: 写入类工具的权限级别
AUTH_DIRECT = "direct"  # 直接执行
AUTH_ASK = "ask"  # 须用户要求；指挥家提出时出确认卡片
AUTH_ALWAYS = "always"  # 总是确认

#: 工具适用范围（RQ-21）：场外（桌面）与局内都能用，或只在局内可用
SCOPE_ANYWHERE = "anywhere"
SCOPE_IN_GAME = "in_game"


@dataclass
class ConductorContext:
    """工具执行上下文：当前房间 + 提案回调 + 授权放行标记。"""

    session: RoomSession
    hub: RoomHub
    authorized: bool = False  # 用户已同意，按原始调用执行（跳过闸门）

    async def propose(self, kind: str, payload: dict[str, Any], summary: str) -> str:
        """生成待确认卡片并广播，返回给模型的结果文本。"""
        from .room import propose_pending

        pending_id = await propose_pending(self.session, kind, payload, summary)
        return f"已提交确认卡片（{summary}），等待用户同意，待确认编号 {pending_id}。"


class EmptyArgs(BaseModel):
    """无参数工具。"""


class WriteArgs(BaseModel):
    """写入类工具公共参数：调用依据。"""

    basis: Literal["user", "conductor"] = Field(
        default="conductor",
        description="调用依据：用户明确要求时填 user；指挥家自行提出时填 conductor。"
        "系统据此决定是否先出确认卡片。",
    )


def basis_label(args: BaseModel) -> str:
    return "用户要求" if getattr(args, "basis", "conductor") == "user" else "指挥家提出"


class _Tool:
    name = ""
    description = ""
    is_write = False
    auth = AUTH_DIRECT
    scope = SCOPE_ANYWHERE  # 适用范围（RQ-21）：声明式属性，run 里统一检查
    args_schema: type[BaseModel] = EmptyArgs

    def __init__(self, ctx: ConductorContext) -> None:
        self.ctx = ctx

    def in_game(self) -> bool:
        """局内判定：房间里的对局尚未结束（待开始/进行中/暂停）。"""
        return self.ctx.session.engine.status in ("pending", "running", "paused")

    def summarize(self, args: BaseModel) -> str:  # noqa: ARG002
        return self.description.split("。")[0]

    def describe(self, args: BaseModel) -> str:
        """工作记录摘要：写入类附带依据（计划 6.4）。"""
        base = self.summarize(args)
        if self.is_write:
            return f"{base}（依据：{basis_label(args)}）"
        return base

    def needs_confirm(self, args: BaseModel) -> bool:
        if self.auth == AUTH_ALWAYS:
            return True
        if self.auth == AUTH_ASK:
            return getattr(args, "basis", "conductor") != "user"
        return False

    def precheck(self, args: BaseModel) -> str | None:  # noqa: ARG002
        """出卡片前的可行性检查：返回错误文本则不执行、不出卡片（便于模型自纠）。"""
        return None

    async def run(self, args: BaseModel) -> str:
        """适用范围与授权闸门：局外调用局内工具直接拒绝；需要确认时出卡片。"""
        if self.scope == SCOPE_IN_GAME and not self.in_game():
            return "该工具只在局内可用：当前没有进行中的对局。"
        if self.is_write:
            problem = self.precheck(args)
            if problem:
                return problem
            if not self.ctx.authorized and self.needs_confirm(args):
                summary = self.describe(args)
                return await self.ctx.propose(
                    PENDING_TOOL_CALL,
                    {"tool": self.name, "args": args.model_dump(), "summary": summary},
                    summary,
                )
        return await self._run(args)

    async def _run(self, args: BaseModel) -> str:
        raise NotImplementedError


# ----------------------------- 只读工具 -----------------------------


class ReadGuideArgs(BaseModel):
    pass


class ReadGuideTool(_Tool):
    name = "read_guide"
    description = (
        "读取规则包写作指南：格式版本、字段、阶段/行动/条件语法、校验要点。写规则包之前必须先读。"
    )

    async def _run(self, args: ReadGuideArgs) -> str:  # noqa: ARG002
        return generate_guide()


class ListPresetsArgs(BaseModel):
    pass


class ListPresetsTool(_Tool):
    name = "list_presets"
    description = "列出玩法预设（id、名称、简介、辩题、规则版本）。"

    async def _run(self, args: ListPresetsArgs) -> str:  # noqa: ARG002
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

    async def _run(self, args: GetPresetArgs) -> str:
        preset = library_store.get_preset(args.presetId)
        if preset is None:
            return f"玩法预设不存在：{args.presetId}"
        import json

        return json.dumps(preset, ensure_ascii=False, indent=1)[:12000]


class ListCharactersArgs(BaseModel):
    pass


class ListCharactersTool(_Tool):
    name = "list_characters"
    description = (
        "列出角色库（编号、槽位、名称、完整风格、公开角色定位、默认文字连接、素材 id），"
        "并标注当前对局的临时角色。创建对局时凭槽位绑定角色。"
    )

    async def _run(self, args: ListCharactersArgs) -> str:  # noqa: ARG002
        chars = library_store.list_characters()
        lines = []
        for c in chars:
            duty = str(c.get("publicDuty", "") or "") or "—"
            conn = str(c.get("connectionId", "") or "") or "默认"
            lines.append(
                f"- id={c.get('id')}｜slot={c.get('slot')}｜{c.get('name')}"
                f"｜风格：{c.get('style', '')}｜定位：{duty}"
                f"｜连接：{conn}｜素材 {c.get('materialId', '')}"
            )
        if not lines:
            lines.append("（角色库为空。）")
        # 当前对局的临时角色标注（F-17）
        temp = [m for m in self.ctx.session.cast.values() if m.get("temporary")]
        if temp:
            lines.append("当前对局的临时角色（不在角色库，只存在于本局）：")
            for m in temp:
                lines.append(
                    f"- slot={m.get('roleId')}｜{m.get('personaName')}（临时）"
                    f"｜风格：{m.get('style', '')}"
                )
        return "\n".join(lines)


class ValidateRulesArgs(BaseModel):
    rulesPackage: dict[str, Any] = Field(description="完整的规则包 JSON（duet-rules-v1）")


class ValidateRulesTool(_Tool):
    name = "validate_rules"
    description = (
        "校验规则包。返回通过或错误清单；有错误时按提示修正后再试。未通过校验不能创建对局。"
    )

    args_schema = ValidateRulesArgs

    async def _run(self, args: ValidateRulesArgs) -> str:
        errors = validate_rule_package(args.rulesPackage)
        if errors:
            return "校验未通过：\n" + "\n".join(f"{i + 1}. {e}" for i, e in enumerate(errors))
        return "校验通过：规则包格式合法，可以创建对局或保存为预设。"


class ListGamesArgs(BaseModel):
    pass


class ListGamesTool(_Tool):
    name = "list_games"
    description = "列出对局（id、名称、状态、胜方、是否当前）。"

    async def _run(self, args: ListGamesArgs) -> str:  # noqa: ARG002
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


class GetGameArgs(BaseModel):
    gameId: str = Field(default="", description="对局 id；留空表示当前对局")


class GetGameTool(_Tool):
    name = "get_game"
    description = "读取对局状态摘要（阶段、行动者、每个角色的剩余额度、胜负）。"
    args_schema = GetGameArgs

    async def _run(self, args: GetGameArgs) -> str:
        game_id = args.gameId or game_store.get_current_game_id() or ""
        row = game_store.load_game(game_id)
        if row is None:
            return f"对局不存在：{game_id}"
        lines = [
            f"对局 {row['id']}：{row['name']}",
            f"状态：{row['status']}｜阶段：{row.get('stage_id') or '无'}"
            f"｜行动者：{row.get('actor') or '无'}",
        ]
        # 每个角色的剩余额度（活跃会话取实时值；归档对局取快照）
        session = self.ctx.hub.get_session(game_id)
        quota: dict[str, Any] = {}
        roles: list[Any] = []
        if session is not None:
            engine = session.engine
            quota = engine.quota
            roles = engine.rules.roles
        else:
            import json as _json

            snap = _json.loads(row.get("snapshot_json") or "{}")
            quota = snap.get("quota") or {}
        for role in roles or []:
            left = quota.get(role.id, 0.0) if roles else 0.0
            lines.append(f"- {role.id}（{role.name}）剩余 {left:.0f} 秒")
        if not roles and quota:
            lines.append("额度池：" + "、".join(f"{k}={v:.0f}s" for k, v in quota.items()))
        if row.get("winner"):
            lines.append(f"胜方：{row['winner']}｜结束原因：{row.get('ended_reason') or ''}")
        return "\n".join(lines)


class GetGameEventsArgs(BaseModel):
    gameId: str = Field(default="", description="对局 id；留空表示当前对局")
    limit: int = Field(default=30, description="最近多少条（最多 100）")


class GetGameEventsTool(_Tool):
    name = "get_game_events"
    description = "读取对局最近事件（发言、主持、阶段、裁决等），用于了解当前局面。"
    args_schema = GetGameEventsArgs

    async def _run(self, args: GetGameEventsArgs) -> str:
        game_id = args.gameId or game_store.get_current_game_id() or ""
        events = game_store.load_events(game_id)[-max(1, min(args.limit, 100)) :]
        if not events:
            return f"对局 {game_id} 没有事件记录。"
        lines = []
        for e in events:
            text = str(e.get("payload", {}).get("text", ""))[:70]
            lines.append(f"#{e['seq']} {e['type']}（{e['source']}）{text}")
        return "\n".join(lines)


class ListServicesArgs(BaseModel):
    pass


class ListServicesTool(_Tool):
    name = "list_services"
    description = "列出四类服务连接选项（名称、模型、是否默认）。不返回任何密钥。"

    async def _run(self, args: ListServicesArgs) -> str:  # noqa: ARG002
        data = provider_store.list_connections()
        defaults = data.get("defaults") or {}
        lines = []
        for c in data.get("connections") or []:
            category = str(c.get("category", ""))
            mark = "（默认）" if defaults.get(category) == c.get("id") else ""
            lines.append(f"- [{category}] {c.get('name')}｜模型 {c.get('model') or '—'}{mark}")
        return "\n".join(lines) if lines else "还没有配置任何服务连接。"


class ListVoicesArgs(BaseModel):
    generation: str = Field(default="", description="合成代际：3.0 / 2.0；留空返回全部")


class ListVoicesTool(_Tool):
    name = "list_voices"
    description = "列出可用音色（按合成代际分组，含 id 与名称）。"
    args_schema = ListVoicesArgs

    async def _run(self, args: ListVoicesArgs) -> str:
        data = voices_lib.list_voices(args.generation or None)
        import json

        text = json.dumps(data, ensure_ascii=False)
        return text[:6000]


# ----------------------------- 角色工具（F-17：围绕对局阵容工作） -----------------------------


def _validate_text_connection(connection_id: str) -> str | None:
    """文字连接校验：存在且是文字类。返回错误文本或 None。"""
    if not connection_id:
        return None
    record = provider_store.get_connection(connection_id)
    if record is None:
        return f"文字连接不存在：{connection_id}"
    if (record.get("category") or "text") != "text":
        return f"连接 {connection_id} 不是文字类连接，不能指定为角色模型。"
    return None


def _temp_character_from_slot(slot: str, name: str) -> dict[str, Any]:
    """按 F-17 的初始配置构造临时角色：音色/立绘取该槽位内置角色，连接留空用默认。"""
    from .room import _builtin_character_for_slot

    builtin = _builtin_character_for_slot(slot) or {}
    return {
        "slot": slot,
        "id": f"temp-{uuid.uuid4().hex[:8]}",
        "name": name,
        "voices": {str(k): str(v) for k, v in (builtin.get("voices") or {}).items()},
        "materialId": str(builtin.get("materialId", "") or ""),
        "publicDuty": "",
        "style": "",
        "connectionId": "",
    }


class CreateTempCharacterArgs(WriteArgs):
    name: str = Field(description="角色名")
    style: str = Field(description="性格与说话风格（一到两句）")
    faction: str = Field(
        default="", description="所属阵营 id（见对局的 factions）；留空取第一个阵营"
    )
    slot: str = Field(
        default="", description="要占据的槽位（roleId）；留空取该阵营第一个未被临时角色占据的槽位"
    )
    publicDuty: str = Field(default="", description="公开角色定位（一句，观众视角的角色简介）")


class CreateTempCharacterTool(_Tool):
    name = "create_temp_character"
    description = (
        "为当前对局创建一个临时角色，直接写入本局阵容（不进角色库）。"
        "音色、立绘沿用该槽位内置角色；要入库必须再走 save_character_preset。"
    )
    is_write = True  # 直接执行（不确认）：只影响本局
    scope = SCOPE_IN_GAME
    args_schema = CreateTempCharacterArgs

    def summarize(self, args: CreateTempCharacterArgs) -> str:
        return f"为对局创建临时角色「{args.name}」"

    def _pick_slot(self, faction_id: str, wanted_slot: str) -> str | None:
        session = self.ctx.session
        engine = session.engine
        faction_roles = [r.id for r in engine.rules.roles if r.faction == faction_id]
        if wanted_slot:
            return wanted_slot if wanted_slot in session.cast else None
        for role_id in faction_roles:
            member = session.cast.get(role_id) or {}
            if not member.get("temporary"):
                return role_id
        return faction_roles[0] if faction_roles else None

    def precheck(self, args: CreateTempCharacterArgs) -> str | None:
        engine = self.ctx.session.engine
        faction_id = args.faction
        if faction_id and faction_id not in {f.id for f in engine.rules.factions}:
            return f"阵营不存在：{args.faction}（见对局的 factions）"
        if args.slot and args.slot not in self.ctx.session.cast:
            return f"槽位不存在：{args.slot}（见快照的 cast/roles）"
        return None

    async def _run(self, args: CreateTempCharacterArgs) -> str:
        from .room import _cast_member_snapshot

        session = self.ctx.session
        engine = session.engine
        faction_id = args.faction or engine.rules.factions[0].id
        slot = self._pick_slot(faction_id, args.slot)
        if slot is None:
            return "没有可用的槽位。"
        temp = _temp_character_from_slot(slot, args.name)
        temp["style"] = args.style.strip()
        temp["publicDuty"] = args.publicDuty.strip()
        session.cast[slot] = _cast_member_snapshot(slot, temp, temporary=True)
        session.persist()
        import asyncio

        try:
            asyncio.get_running_loop()
            asyncio.ensure_future(session.broadcast({"type": "game_update", **_snap(session)}))
        except RuntimeError:
            pass
        return (
            f"临时角色「{args.name}」已加入本局阵容（槽位 {slot}），原角色在本局不再出现。"
            "要保存进角色库请用 save_character_preset（会出确认卡片）。"
        )


class SaveCharacterPresetArgs(WriteArgs):
    roleId: str = Field(default="", description="局内来源：对局内角色 id（见快照的 cast）")
    name: str = Field(default="", description="场外来源：角色名（roleId 留空时必填）")
    style: str = Field(default="", description="场外来源：性格与说话风格")
    publicDuty: str = Field(default="", description="公开角色定位（可选）")
    voiceId: str = Field(default="", description="场外来源：音色 id（可选；两代不通用）")
    generation: str = Field(default="", description="音色代际 3.0 / 2.0（默认 3.0）")
    connectionId: str = Field(default="", description="默认文字连接编号（可选）")
    characterId: str = Field(default="", description="要更新的角色编号；留空新建")


class SaveCharacterPresetTool(_Tool):
    name = "save_character_preset"
    description = (
        "把角色保存进角色库（总是出确认卡片，同意后才入库）。"
        "局内可从当前对局阵容保存；场外按名称/定位/风格/音色保存。"
        "同名或同编号视为更新。"
    )
    is_write = True
    auth = AUTH_ALWAYS
    args_schema = SaveCharacterPresetArgs

    def _resolve_source(self, args: SaveCharacterPresetArgs) -> tuple[dict[str, Any] | None, str]:
        """来源优先：局内阵容；否则按显式参数（RQ-23 场外建角色唯一入口）。"""
        member = self.ctx.session.cast.get(args.roleId) if args.roleId else None
        if args.roleId and member is None:
            return None, f"当前对局里没有角色：{args.roleId}"
        if member is not None:
            character = {
                "id": args.characterId or str(member.get("characterId", "") or ""),
                "slot": args.roleId,
                "name": member.get("personaName", ""),
                "publicDuty": member.get("publicDuty", ""),
                "style": member.get("style", ""),
                "voices": dict(member.get("voices") or {}),
                "materialId": member.get("portrait", ""),
                "connectionId": member.get("connectionId", ""),
            }
            return character, ""
        # 场外：按参数构造
        name = args.name.strip()
        style = args.style.strip()
        if not name or not style:
            return None, "保存角色预设需要名称与风格（roleId 仅局内可用）。"
        problem = _validate_text_connection(args.connectionId)
        if problem:
            return None, problem
        generation = args.generation if args.generation in ("3.0", "2.0") else "3.0"
        voices = (
            {generation: args.voiceId}
            if args.voiceId
            else {
                "3.0": voices_lib.default_voice_id("3.0"),
                "2.0": voices_lib.default_voice_id("2.0"),
            }
        )
        return {
            "id": args.characterId or f"char-{uuid.uuid4().hex[:8]}",
            "slot": "",
            "name": name,
            "publicDuty": args.publicDuty.strip(),
            "style": style,
            "voices": voices,
            "materialId": "",
            "connectionId": args.connectionId.strip(),
        }, ""

    def summarize(self, args: SaveCharacterPresetArgs) -> str:
        label = args.roleId or args.name or "角色"
        return f"请求保存角色预设「{label}」"

    def precheck(self, args: SaveCharacterPresetArgs) -> str | None:
        character, problem = self._resolve_source(args)
        if problem:
            return problem
        existing = library_store.get_character(character["id"]) if character["id"] else None
        if existing is None and character.get("slot"):
            # 局内来源但角色不在库（临时角色）：入库为新增
            pass
        return None

    async def _run(self, args: SaveCharacterPresetArgs) -> str:
        character, problem = self._resolve_source(args)
        if problem:
            return problem
        assert character is not None
        if not character.get("id"):
            character["id"] = f"char-{uuid.uuid4().hex[:8]}"
        saved = library_store.save_character(character)
        slot = saved.get("slot") or "—"
        return (
            f"角色已入库：{saved.get('name')}（id {saved.get('id')}，slot {slot}）。"
            "已建对局的阵容不受影响。"
        )


class UpdateCharacterPresetArgs(WriteArgs):
    characterId: str = Field(description="要修改的角色编号（list_characters）")
    name: str = Field(default="", description="新名称（留空不改）")
    style: str = Field(default="", description="新风格（留空不改）")
    publicDuty: str = Field(default="", description="新公开角色定位（留空不改）")
    connectionId: str = Field(default="", description="新默认文字连接编号（留空不改）")
    voiceId: str = Field(default="", description="新音色 id（留空不改；需搭配 generation）")
    generation: str = Field(default="", description="音色代际 3.0 / 2.0")


class UpdateCharacterPresetTool(_Tool):
    name = "update_character_preset"
    description = (
        "修改角色库里的角色预设（须用户要求；指挥家自行提出时出确认卡片）。已建对局不受影响。"
    )
    is_write = True
    auth = AUTH_ASK
    args_schema = UpdateCharacterPresetArgs

    def summarize(self, args: UpdateCharacterPresetArgs) -> str:
        return f"修改角色预设 {args.characterId}"

    def _changes(self, args: UpdateCharacterPresetArgs) -> dict[str, Any]:
        changes: dict[str, Any] = {}
        if args.name.strip():
            changes["name"] = args.name.strip()
        if args.style.strip():
            changes["style"] = args.style.strip()
        if args.publicDuty.strip():
            changes["publicDuty"] = args.publicDuty.strip()
        if args.connectionId.strip():
            changes["connectionId"] = args.connectionId.strip()
        if args.voiceId.strip():
            generation = args.generation if args.generation in ("3.0", "2.0") else "3.0"
            char = library_store.get_character(args.characterId) or {}
            voices = {str(k): str(v) for k, v in (char.get("voices") or {}).items()}
            voices[generation] = args.voiceId.strip()
            changes["voices"] = voices
        return changes

    def precheck(self, args: UpdateCharacterPresetArgs) -> str | None:
        if library_store.get_character(args.characterId) is None:
            return f"角色不存在：{args.characterId}"
        problem = _validate_text_connection(args.connectionId)
        if problem:
            return problem
        if args.voiceId.strip() and voices_lib.find_voice(args.voiceId.strip()) is None:
            return f"音色不存在：{args.voiceId}（用 list_voices 查询）"
        if not self._changes(args):
            return "没有给出任何要修改的字段。"
        return None

    async def _run(self, args: UpdateCharacterPresetArgs) -> str:
        changes = self._changes(args)
        updated = library_store.update_character(args.characterId, changes)
        if updated is None:
            return f"角色不存在：{args.characterId}"
        return (
            f"角色预设已修改：{updated.get('name')}（{args.characterId}）。已建对局的阵容不受影响。"
        )


class DeleteCharacterPresetArgs(WriteArgs):
    characterId: str = Field(description="要删除的角色编号（list_characters）")


class DeleteCharacterPresetTool(_Tool):
    name = "delete_character_preset"
    description = (
        "删除角色库里的角色预设（须用户要求；指挥家自行提出时出确认卡片）。"
        "被预设引用的槽位在建局时回落到该槽位的内置角色。"
    )
    is_write = True
    auth = AUTH_ASK
    args_schema = DeleteCharacterPresetArgs

    def summarize(self, args: DeleteCharacterPresetArgs) -> str:
        return f"删除角色预设 {args.characterId}"

    def precheck(self, args: DeleteCharacterPresetArgs) -> str | None:
        char = library_store.get_character(args.characterId)
        if char is None:
            return f"角色不存在：{args.characterId}"
        return None

    async def _run(self, args: DeleteCharacterPresetArgs) -> str:
        char = library_store.get_character(args.characterId)
        ok = library_store.delete_character(args.characterId)
        if not ok:
            return f"角色不存在：{args.characterId}"
        slot = str((char or {}).get("slot", "") or "")
        note = f"槽位 {slot} 今后建局回落到内置角色。" if slot else ""
        return f"角色预设已删除：{(char or {}).get('name')}（{args.characterId}）。{note}"


class CreateGameArgs(WriteArgs):
    presetId: str = Field(description="玩法预设 id（见 list_presets）")


class CreateGameTool(_Tool):
    name = "create_game"
    description = "用现有玩法预设创建一个待开始对局（自动切换为当前对局）。"
    is_write = True
    args_schema = CreateGameArgs

    def summarize(self, args: CreateGameArgs) -> str:
        return f"从预设 {args.presetId} 创建对局"

    async def _run(self, args: CreateGameArgs) -> str:
        try:
            game_id = self.ctx.hub.create_game(args.presetId)
        except ValueError as e:
            return f"创建失败：{e}"
        await self.ctx.session.broadcast(
            {"type": "game_changed", "gameId": game_id, "gameIdFrom": self.ctx.session.game_id}
        )
        return f"已创建待开始对局 {game_id} 并切换为当前对局。"


class CreateGameFromRulesArgs(WriteArgs):
    name: str = Field(description="对局名称（会显示在对局列表）")
    topic: str = Field(default="", description="辩题或主题（一段话）")
    rulesPackage: dict[str, Any] = Field(description="完整规则包 JSON（先经 validate_rules）")
    tempCharacters: list[dict[str, Any]] = Field(
        default_factory=list,
        description="随局带入的临时角色列表（每项含 slot/name/style，可选 publicDuty）；"
        "音色、立绘沿用该槽位内置角色，不进角色库",
    )


class CreateGameFromRulesTool(_Tool):
    name = "create_game_from_rules"
    description = (
        "用自定义规则包创建一个待开始对局（自动切换为当前对局）。"
        "规则包必须先通过 validate_rules；阵容按内置角色库自动绑定，"
        "可用 tempCharacters 一并带入临时角色覆盖对应槽位。"
    )
    is_write = True
    args_schema = CreateGameFromRulesArgs

    def summarize(self, args: CreateGameFromRulesArgs) -> str:
        suffix = f"（含 {len(args.tempCharacters)} 个临时角色）" if args.tempCharacters else ""
        return f"按自定义规则创建对局「{args.name}」{suffix}"

    async def _run(self, args: CreateGameFromRulesArgs) -> str:
        errors = validate_rule_package(args.rulesPackage)
        if errors:
            return "规则包未通过校验，不能创建对局：\n" + "\n".join(
                f"{i + 1}. {e}" for i, e in enumerate(errors)
            )
        parse_rule_package(args.rulesPackage)  # 双保险：能解析才继续
        from ..engine.model import parse_rule_package as _parse

        try:
            rules = _parse(args.rulesPackage)
        except Exception as e:  # noqa: BLE001
            return f"创建失败：{e}"
        # 临时角色的槽位必须在规则包里存在
        slot_ids = {r.id for r in rules.roles}
        bad = [t.get("slot") for t in args.tempCharacters if t.get("slot") not in slot_ids]
        if bad:
            return f"临时角色的槽位不存在：{bad}（规则包里的槽位：{sorted(slot_ids)}）"
        try:
            game_id = self.ctx.hub.create_game_from_rules(
                args.rulesPackage,
                name=args.name,
                preset=args.name,
                topic=args.topic,
                temp_characters=args.tempCharacters,
            )
        except Exception as e:  # noqa: BLE001
            return f"创建失败：{e}"
        await self.ctx.session.broadcast(
            {"type": "game_changed", "gameId": game_id, "gameIdFrom": self.ctx.session.game_id}
        )
        return f"已创建待开始对局 {game_id}，辩题「{args.topic}」，并切换为当前对局。"


class SavePresetArgs(WriteArgs):
    name: str = Field(description="玩法预设名称")
    topic: str = Field(default="", description="默认辩题；留空且有当前对局时取对局辩题")
    rulesPackage: dict[str, Any] = Field(description="完整规则包 JSON（先经 validate_rules）")
    intro: str = Field(default="", description="一句话简介")
    cast: list[dict[str, Any]] = Field(
        default_factory=list,
        description="阵容（每项 slot+characterId）；有当前对局时可省略（取对局阵容）",
    )
    backgroundId: str = Field(
        default="", description="舞台背景素材 id；留空且有当前对局时取对局背景"
    )


class SavePresetTool(_Tool):
    name = "save_preset"
    description = (
        "把规则包保存为玩法预设（总是出确认卡片，同意后才入库）。规则包必须先通过 validate_rules。"
        "有当前对局时阵容/背景/辩题取当前对局的；没有当前对局时必须显式传阵容。"
        "阵容里含临时角色时拒绝：先用 save_character_preset 把角色入库。"
    )
    is_write = True
    auth = AUTH_ALWAYS
    args_schema = SavePresetArgs

    def summarize(self, args: SavePresetArgs) -> str:
        return f"请求保存玩法预设「{args.name}」"

    def _cast_source(
        self, args: SavePresetArgs
    ) -> tuple[list[dict[str, Any]], str, str, str | None]:
        """返回（阵容条目、辩题、背景、错误）。有当前对局时以对局为准（F-20）。"""
        session = self.ctx.session
        has_current_game = session.engine.status in ("pending", "running", "paused")
        if args.cast:
            items = [
                {"slot": str(c.get("slot", "")), "characterId": str(c.get("characterId", ""))}
                for c in args.cast
                if c.get("slot")
            ]
            return items, args.topic, args.backgroundId, None
        if not has_current_game:
            return [], "", "", "没有当前对局：保存预设必须显式传入阵容（cast）。"
        members = []
        for member in session.cast.values():
            if member.get("temporary"):
                return (
                    [],
                    "",
                    "",
                    (
                        f"当前对局阵容含临时角色「{member.get('personaName')}」"
                        f"（槽位 {member.get('roleId')}）：先用 save_character_preset 把它入库，"
                        "再保存预设。"
                    ),
                )
            members.append(
                {
                    "slot": str(member.get("roleId", "")),
                    "characterId": str(member.get("characterId", "")),
                }
            )
        topic = args.topic or session.topic
        background = args.backgroundId or session.background_id
        return members, topic, background, None

    def precheck(self, args: SavePresetArgs) -> str | None:
        _items, _topic, _bg, problem = self._cast_source(args)
        if problem:
            return problem
        return None

    async def _run(self, args: SavePresetArgs) -> str:
        errors = validate_rule_package(args.rulesPackage)
        if errors:
            return "规则包未通过校验，不能保存为预设：\n" + "\n".join(
                f"{i + 1}. {e}" for i, e in enumerate(errors)
            )
        items, topic, background, problem = self._cast_source(args)
        if problem:
            return problem
        preset = {
            "id": f"preset-{uuid.uuid4().hex[:8]}",
            "name": args.name,
            "intro": args.intro or args.name,
            "topic": topic,
            "rulesPackage": args.rulesPackage,
            "cast": items,
            "scene": {"description": "默认舞台", "backgroundId": background or "background-room"},
        }
        library_store.save_preset(preset)
        return (
            f"玩法预设已保存：{args.name}（{preset['id']}，"
            f"阵容 {len(items)} 个角色，背景 {background or '默认'}）。"
        )


class UpdatePresetArgs(WriteArgs):
    presetId: str = Field(description="要修改的玩法预设 id（list_presets）")
    name: str = Field(default="", description="新名称（留空不改）")
    intro: str = Field(default="", description="新简介（留空不改）")
    topic: str = Field(default="", description="新默认辩题（留空不改）")
    rulesPackage: dict[str, Any] | None = Field(
        default=None, description="新规则包 JSON（传入则先经校验）"
    )
    cast: list[dict[str, Any]] | None = Field(
        default=None, description="新阵容（每项 slot+characterId）"
    )
    backgroundId: str = Field(default="", description="新舞台背景素材 id")


class UpdatePresetTool(_Tool):
    name = "update_preset"
    description = (
        "修改玩法预设（名称、简介、辩题、规则包、阵容、场景；须用户要求，"
        "指挥家自行提出时出确认卡片）。内置预设同样可改；已建好的对局不受影响。"
    )
    is_write = True
    auth = AUTH_ASK
    args_schema = UpdatePresetArgs

    def summarize(self, args: UpdatePresetArgs) -> str:
        return f"修改玩法预设 {args.presetId}"

    def _changes(self, args: UpdatePresetArgs) -> tuple[dict[str, Any], str | None]:
        changes: dict[str, Any] = {}
        if args.name.strip():
            changes["name"] = args.name.strip()
        if args.intro.strip():
            changes["intro"] = args.intro.strip()
        if args.topic.strip():
            changes["topic"] = args.topic.strip()
        if args.rulesPackage is not None:
            errors = validate_rule_package(args.rulesPackage)
            if errors:
                return {}, "规则包未通过校验：\n" + "\n".join(
                    f"{i + 1}. {e}" for i, e in enumerate(errors)
                )
            changes["rulesPackage"] = args.rulesPackage
        if args.cast is not None:
            changes["cast"] = [
                {"slot": str(c.get("slot", "")), "characterId": str(c.get("characterId", ""))}
                for c in args.cast
                if c.get("slot")
            ]
        if args.backgroundId.strip():
            changes["scene"] = {"description": "默认舞台", "backgroundId": args.backgroundId}
        if not changes:
            return {}, "没有给出任何要修改的字段。"
        return changes, None

    def precheck(self, args: UpdatePresetArgs) -> str | None:
        if library_store.get_preset(args.presetId) is None:
            return f"玩法预设不存在：{args.presetId}"
        _changes, problem = self._changes(args)
        if problem:
            return problem
        return None

    async def _run(self, args: UpdatePresetArgs) -> str:
        changes, problem = self._changes(args)
        if problem:
            return problem
        updated = library_store.update_preset(args.presetId, changes)
        if updated is None:
            return f"玩法预设不存在：{args.presetId}"
        return f"玩法预设已修改：{updated.get('name')}（{args.presetId}）。已建好的对局不受影响。"


class DeletePresetArgs(WriteArgs):
    presetId: str = Field(description="要删除的玩法预设 id（list_presets）")


class DeletePresetTool(_Tool):
    name = "delete_preset"
    description = (
        "删除玩法预设（须用户要求，指挥家自行提出时出确认卡片）。"
        "内置预设同样可删；已建好的对局照常打开。"
    )
    is_write = True
    auth = AUTH_ASK
    args_schema = DeletePresetArgs

    def summarize(self, args: DeletePresetArgs) -> str:
        return f"删除玩法预设 {args.presetId}"

    def precheck(self, args: DeletePresetArgs) -> str | None:
        if library_store.get_preset(args.presetId) is None:
            return f"玩法预设不存在：{args.presetId}"
        return None

    async def _run(self, args: DeletePresetArgs) -> str:
        preset = library_store.get_preset(args.presetId)
        ok = library_store.delete_preset(args.presetId)
        if not ok:
            return f"玩法预设不存在：{args.presetId}"
        name = (preset or {}).get("name")
        return f"玩法预设已删除：{name}（{args.presetId}）。已建好的对局照常打开。"


# ----------------------------- 对局控制类工具 -----------------------------


class StartGameArgs(WriteArgs):
    gameId: str = Field(default="", description="对局 id；留空表示当前对局")


class StartGameTool(_Tool):
    name = "start_game"
    description = "开始一个待开始的对局（自动切换为当前对局；原进行中的对局自动暂停）。"
    is_write = True
    args_schema = StartGameArgs

    def summarize(self, args: StartGameArgs) -> str:
        return f"开始对局 {args.gameId or '当前对局'}"

    async def _run(self, args: StartGameArgs) -> str:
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


class PauseGameArgs(WriteArgs):
    gameId: str = Field(default="", description="对局 id；留空表示当前对局")


class PauseGameTool(_Tool):
    name = "pause_game"
    description = "暂停当前进行中的对局。"
    is_write = True
    args_schema = PauseGameArgs

    def summarize(self, args: PauseGameArgs) -> str:
        return f"暂停对局 {args.gameId or '当前对局'}"

    async def _run(self, args: PauseGameArgs) -> str:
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


class ResumeGameArgs(WriteArgs):
    gameId: str = Field(default="", description="对局 id；留空表示当前对局")


class ResumeGameTool(_Tool):
    name = "resume_game"
    description = "继续一个已暂停的对局。"
    is_write = True
    args_schema = ResumeGameArgs

    def summarize(self, args: ResumeGameArgs) -> str:
        return f"继续对局 {args.gameId or '当前对局'}"

    async def _run(self, args: ResumeGameArgs) -> str:
        from .room import resume_game_session

        game_id = args.gameId or game_store.get_current_game_id() or self.ctx.session.game_id
        session = self.ctx.hub.get_session(game_id)
        if session is None:
            return f"对局不存在：{game_id}"
        if session.engine.status != "paused":
            return f"对局状态为 {session.engine.status}，不在暂停中。"
        await resume_game_session(session)
        return f"对局 {game_id} 已继续。"


class EndGameArgs(WriteArgs):
    reason: str = Field(default="用户要求结束", description="结束原因（一句）")


class EndGameTool(_Tool):
    name = "end_game"
    description = (
        "结束当前对局：待开始的对局直接结束；进行中/暂停中的对局须用户要求，"
        "指挥家自行提出时出确认卡片。"
    )
    is_write = True
    auth = AUTH_ASK
    args_schema = EndGameArgs

    def summarize(self, args: EndGameArgs) -> str:
        return f"结束当前对局（{args.reason}）"

    def needs_confirm(self, args: EndGameArgs) -> bool:
        # 待开始的对局直接结束；进行中/暂停中的须用户明确要求
        if self.ctx.session.engine.status == "pending":
            return False
        return args.basis != "user"

    def precheck(self, args: EndGameArgs) -> str | None:  # noqa: ARG002
        status = self.ctx.session.engine.status
        if status not in ("running", "paused", "pending"):
            return f"对局状态为 {status}，不能结束。"
        return None

    async def _run(self, args: EndGameArgs) -> str:
        status = self.ctx.session.engine.status
        if status not in ("running", "paused", "pending"):
            return f"对局状态为 {status}，不能结束。"
        event = self.ctx.session.engine.end("user_request")
        # 对局结束即无「下一位」：待选计时一并取消（F-04 #9）
        from .room import _cancel_pending_timer

        _cancel_pending_timer(self.ctx.session)
        self.ctx.session.persist([event])
        await self.ctx.session.broadcast_events([event])
        await self.ctx.session.broadcast({"type": "game_update", **_snap(self.ctx.session)})
        return f"对局已结束（{args.reason}）。"


class DeleteGameArgs(WriteArgs):
    gameId: str = Field(description="对局 id（须已结束）")


class DeleteGameTool(_Tool):
    name = "delete_game"
    description = (
        "删除一个已结束的对局（须用户要求；指挥家自行提出时出确认卡片）。只能删已结束的对局。"
    )
    is_write = True
    auth = AUTH_ASK
    args_schema = DeleteGameArgs

    def summarize(self, args: DeleteGameArgs) -> str:
        return f"删除对局 {args.gameId}"

    def precheck(self, args: DeleteGameArgs) -> str | None:
        row = game_store.load_game(args.gameId)
        if row is None:
            return f"对局不存在：{args.gameId}"
        if row["status"] != "ended":
            return f"对局 {args.gameId} 状态为 {row['status']}，只能删除已结束的对局。"
        return None

    async def _run(self, args: DeleteGameArgs) -> str:
        row = game_store.load_game(args.gameId)
        if row is None:
            return f"对局不存在：{args.gameId}"
        if row["status"] != "ended":
            return f"对局 {args.gameId} 状态为 {row['status']}，只能删除已结束的对局。"
        ok, reason = game_store.delete_game(args.gameId)
        if not ok:
            return f"删除失败：{reason}"
        self.ctx.hub.sessions.pop(args.gameId, None)
        return f"对局已删除：{row['name'] or args.gameId}。"


class RematchArgs(WriteArgs):
    pass


class RematchTool(_Tool):
    name = "rematch"
    description = "用当前对局的玩法再来一局（创建一个新的待开始对局并切换为当前）。"
    is_write = True

    def summarize(self, args: RematchArgs) -> str:  # noqa: ARG002
        return "再来一局"

    async def _run(self, args: RematchArgs) -> str:  # noqa: ARG002
        current = game_store.get_current_game_id() or self.ctx.session.game_id
        try:
            new_id = self.ctx.hub.rematch(current)
        except ValueError as e:
            return f"再来一局失败：{e}"
        await self.ctx.session.broadcast(
            {"type": "game_changed", "gameId": new_id, "gameIdFrom": self.ctx.session.game_id}
        )
        return f"已创建新的待开始对局 {new_id} 并切换为当前对局。"


class SwitchGameArgs(WriteArgs):
    gameId: str = Field(description="要对局 id")


class SwitchGameTool(_Tool):
    name = "switch_game"
    description = "切换当前对局（原进行中的对局自动暂停并说明）。"
    is_write = True
    args_schema = SwitchGameArgs

    def summarize(self, args: SwitchGameArgs) -> str:
        return f"切换当前对局到 {args.gameId}"

    async def _run(self, args: SwitchGameArgs) -> str:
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


# ----------------------------- 主持与编排（阶段 10） -----------------------------


class HostSpeechArgs(WriteArgs):
    text: str = Field(description="主持发言内容（公开或定向）")
    visibility: Literal["public", "role"] = Field(
        default="public", description="public=全体可见；role=仅指定角色可见"
    )
    roleId: str = Field(default="", description="visibility=role 时的接收角色 id")


class HostSpeechTool(_Tool):
    name = "host_speech"
    description = (
        "以主持人身份发言（不切换阶段）。公开发言进入全体角色记忆；定向发言只进入指定角色记忆。"
    )
    is_write = True
    args_schema = HostSpeechArgs

    def summarize(self, args: HostSpeechArgs) -> str:
        scope = "公开" if args.visibility == "public" else f"定向 {args.roleId}"
        text = " ".join(args.text.split())[:40]
        return f"主持发言（{scope}）：{text}"

    async def _run(self, args: HostSpeechArgs) -> str:
        directed = args.roleId if args.visibility == "role" else None
        event = self.ctx.session.engine.host_speech(args.text, directed_to=directed)
        self.ctx.session.persist([event])
        await self.ctx.session.broadcast(
            {"type": "event", "event": event.to_dict(), "gameId": self.ctx.session.game_id}
        )
        self.ctx.session.memory.commit_events([event])
        await self.ctx.session.broadcast({"type": "game_update", **_snap(self.ctx.session)})
        scope = "公开" if directed is None else f"定向给 {directed}"
        return f"主持发言已发送（{scope}），已进入{scope}范围的角色记忆。"


class SetDirectiveArgs(WriteArgs):
    text: str = Field(description="编排指示内容（对角色后续发言的临时要求）")
    target: str = Field(default="all", description="作用对象：all / 角色 id / faction:<阵营 id>")
    expiry: Literal["actions", "stage", "event", "manual"] = Field(
        default="actions",
        description="时效：actions 若干次行动 / stage 到本阶段结束 / "
        "event 到指定事件 / manual 手动撤销",
    )
    count: int = Field(default=3, description="expiry=actions 时的行动次数（1-20）")
    event: Literal["stage_entered", "verdict_confirmed", "game_ended"] = Field(
        default="stage_entered", description="expiry=event 时的结束事件"
    )


class SetDirectiveTool(_Tool):
    name = "set_directive"
    description = (
        "设置编排指示：只注入角色后续发言的临时要求，不进入长期记忆。"
        "须用户要求；指挥家自行提出时出确认卡片。"
    )
    is_write = True
    auth = AUTH_ASK
    args_schema = SetDirectiveArgs

    def summarize(self, args: SetDirectiveArgs) -> str:
        return f"设置编排指示（{args.target}·{args.expiry}）：{args.text[:30]}"

    def _validate_target(self, target: str) -> tuple[bool, str]:
        engine = self.ctx.session.engine
        if target == "all":
            return True, "全体角色"
        if target.startswith("faction:"):
            fid = target.split(":", 1)[1]
            faction = next((f for f in engine.rules.factions if f.id == fid), None)
            return (faction is not None), (f"阵营 {faction.name}" if faction else "")
        role = engine.role(target)
        return (role is not None), (role.name if role else "")

    def precheck(self, args: SetDirectiveArgs) -> str | None:
        ok, _label = self._validate_target(args.target)
        if not ok:
            return f"作用对象不存在：{args.target}"
        if args.expiry == "stage" and self.ctx.session.engine.stage() is None:
            return "对局还没有进入阶段，不能设置「到阶段结束」的指示。"
        if args.expiry == "actions" and not (1 <= args.count <= 20):
            return "行动次数须在 1-20 之间。"
        if not args.text.strip():
            return "编排指示内容不能为空。"
        return None

    async def _run(self, args: SetDirectiveArgs) -> str:
        engine = self.ctx.session.engine
        ok, label = self._validate_target(args.target)
        if not ok:
            return f"作用对象不存在：{args.target}"
        stage = engine.stage()
        if args.expiry == "stage" and stage is None:
            return "对局还没有进入阶段，不能设置「到阶段结束」的指示。"
        if args.expiry == "actions":
            count = max(1, min(args.count, 20))
            remaining = count
            value = ""
        else:
            remaining = 0
            value = stage.id if (args.expiry == "stage" and stage) else ""
            if args.expiry == "event":
                value = args.event
        created_seq = engine.events[-1].seq if engine.events else 0
        record = game_store.save_directive(
            game_id=self.ctx.session.game_id,
            text=args.text.strip(),
            target=args.target,
            expiry_kind=args.expiry,
            expiry_value=value,
            remaining=remaining,
            created_seq=created_seq,
        )
        await self.ctx.session.broadcast({"type": "game_update", **_snap(self.ctx.session)})
        return f"编排指示已生效（{record['id']}）：对象 {label}；时效 {self._expiry_label(args)}。"

    @staticmethod
    def _expiry_label(args: SetDirectiveArgs) -> str:
        if args.expiry == "actions":
            return f"后续 {max(1, min(args.count, 20))} 次行动"
        if args.expiry == "stage":
            return "到本阶段结束"
        if args.expiry == "event":
            return f"到事件 {args.event}"
        return "手动撤销"


class ClearDirectiveArgs(WriteArgs):
    directiveId: str = Field(description="要撤销的编排指示 id")


class ClearDirectiveTool(_Tool):
    name = "clear_directive"
    description = "撤销一条编排指示（须用户要求；指挥家自行提出时出确认卡片）。"
    is_write = True
    auth = AUTH_ASK
    args_schema = ClearDirectiveArgs

    def summarize(self, args: ClearDirectiveArgs) -> str:
        return f"撤销编排指示 {args.directiveId}"

    async def _run(self, args: ClearDirectiveArgs) -> str:
        record = game_store.revoke_directive(args.directiveId)
        if record is None:
            return f"编排指示不存在或已失效：{args.directiveId}"
        await self.ctx.session.broadcast({"type": "game_update", **_snap(self.ctx.session)})
        return f"编排指示已撤销：{record['text'][:40]}"


class ListDirectivesArgs(BaseModel):
    pass


class ListDirectivesTool(_Tool):
    name = "list_directives"
    description = "列出当前对局生效中的编排指示（id、对象、时效、内容）。"

    async def _run(self, args: ListDirectivesArgs) -> str:  # noqa: ARG002
        items = game_store.list_directives(self.ctx.session.game_id)
        if not items:
            return "当前没有生效中的编排指示。"
        return "\n".join(
            f"- {d['id']}｜对象 {d['target']}｜{d['expiryKind']}"
            f"{' ×' + str(d['remaining']) if d['expiryKind'] == 'actions' else ''}"
            f"｜{d['text'][:60]}"
            for d in items
        )


# ----------------------------- 生图（阶段 10） -----------------------------


async def _generate_image(
    record: dict[str, Any], prompt: str, *, size: str, transparent: bool
) -> tuple[bytes, dict[str, Any]]:
    """生图入口（独立函数便于测试注入）。"""
    from ..ai import image as image_client

    return await image_client.generate(
        record, prompt, size=size, transparent=transparent, watermark=False
    )


def _image_record() -> dict[str, Any] | None:
    return provider_store.default_connection("image")


class GeneratePortraitArgs(WriteArgs):
    roleId: str = Field(description="对局内角色 id（见快照的 cast/roles）")
    prompt: str = Field(default="", description="补充画面描述；留空按角色风格生成")


class GenerateCharacterPortraitTool(_Tool):
    name = "generate_character_portrait"
    description = (
        "为对局内角色生成形象立绘并应用到当前对局（透明背景）。"
        "生成后只用于当前对局，不改角色库；要写回角色库须再走 save_character_preset。"
        "须用户要求；指挥家自行提出时出确认卡片。"
    )
    is_write = True
    auth = AUTH_ASK
    scope = SCOPE_IN_GAME
    args_schema = GeneratePortraitArgs

    def summarize(self, args: GeneratePortraitArgs) -> str:
        return f"生成对局内角色形象 {args.roleId}"

    def _member(self, role_id: str) -> dict[str, Any] | None:
        return self.ctx.session.cast.get(role_id)

    def precheck(self, args: GeneratePortraitArgs) -> str | None:
        if self._member(args.roleId) is None:
            return f"当前对局里没有角色：{args.roleId}"
        if _image_record() is None:
            return "未配置生图连接，无法生成形象。"
        return None

    async def _run(self, args: GeneratePortraitArgs) -> str:
        member = self._member(args.roleId)
        if member is None:
            return f"当前对局里没有角色：{args.roleId}"
        record = _image_record()
        if record is None:
            return "未配置生图连接，无法生成形象。"
        name = str(member.get("personaName", "") or args.roleId)
        prompt = args.prompt.strip() or (
            f"全身角色立绘，透明背景，{name}，{member.get('style', '')}，"
            "干净线条，柔和光影，舞台角色设定图"
        )
        try:
            data, meta = await _generate_image(record, prompt, size="1024x1536", transparent=True)
        except Exception as e:  # noqa: BLE001
            return f"生图失败：{e}"
        entry = material_store.save_generated(
            kind="portrait",
            name=f"{name} 形象",
            data=data,
            prompt=prompt,
            model=str(meta.get("model") or record.get("model") or ""),
        )
        # 只更新当前对局阵容，随对局快照持久化；角色库不动（F-18）
        member["portrait"] = entry["id"]
        self.ctx.session.persist()
        await self.ctx.session.broadcast({"type": "game_update", **_snap(self.ctx.session)})
        return (
            f"角色形象已生成并应用到当前对局：{name}（素材 {entry['id']}）。"
            "要写回角色库请再走 save_character_preset。"
        )


class GenerateBackgroundArgs(WriteArgs):
    prompt: str = Field(description="小屋背景画面描述")
    apply: bool = Field(default=True, description="生成后是否立即应用到当前房间")


class GenerateBackgroundTool(_Tool):
    name = "generate_background"
    description = "生成小屋背景并应用。须用户要求；指挥家自行提出时出确认卡片，同意后才生成并入库。"
    is_write = True
    auth = AUTH_ASK
    args_schema = GenerateBackgroundArgs

    def summarize(self, args: GenerateBackgroundArgs) -> str:
        return f"生成小屋背景：{args.prompt[:30]}"

    def precheck(self, args: GenerateBackgroundArgs) -> str | None:
        if not args.prompt.strip():
            return "背景画面描述不能为空。"
        if _image_record() is None:
            return "未配置生图连接，无法生成背景。"
        return None

    async def _run(self, args: GenerateBackgroundArgs) -> str:
        record = _image_record()
        if record is None:
            return "未配置生图连接，无法生成背景。"
        prompt = args.prompt.strip()
        if not prompt:
            return "背景画面描述不能为空。"
        try:
            data, meta = await _generate_image(record, prompt, size="1536x1024", transparent=False)
        except Exception as e:  # noqa: BLE001
            return f"生图失败：{e}"
        entry = material_store.save_generated(
            kind="background",
            name="小屋背景",
            data=data,
            prompt=prompt,
            model=str(meta.get("model") or record.get("model") or ""),
        )
        if args.apply:
            self.ctx.session.background_id = entry["id"]
            self.ctx.session.persist()
        await self.ctx.session.broadcast({"type": "game_update", **_snap(self.ctx.session)})
        return f"小屋背景已生成{'并应用' if args.apply else ''}（素材 {entry['id']}）。"


def _snap(session: RoomSession) -> dict[str, Any]:
    from .room import _snapshot_payload

    return _snapshot_payload(session)


# ----------------------------- 角色连接与音色（F-24） -----------------------------


class SetRoleModelArgs(WriteArgs):
    roleId: str = Field(description="对局内角色 id（槽位，见快照的 cast/roles）")
    connectionId: str = Field(description="文字连接编号（list_services 里 text 类）")
    writeToPreset: bool = Field(default=False, description="是否同时写回角色预设（总是出确认卡片）")


class _SetRoleTool(_Tool):
    """「设置角色模型/音色」公共骨架（F-24 / RQ-4 / F-19 表）。

    默认只改当前对局阵容（随快照持久化）；写回角色预设时总是出确认卡片。
    场外没有对局可安放，只局内可用（scope 闸门统一检查）。
    """

    scope = SCOPE_IN_GAME

    def _member(self, role_id: str) -> dict[str, Any] | None:
        return self.ctx.session.cast.get(role_id)

    def needs_confirm(self, args: WriteArgs) -> bool:
        if bool(getattr(args, "writeToPreset", False)):
            return True  # 写回角色预设：总是确认（RQ-4）
        return getattr(args, "basis", "conductor") != "user"

    def _write_back_preset(self, member: dict[str, Any], changes: dict[str, Any]) -> str:
        char = library_store.get_character(str(member.get("characterId", "")))
        if char is None:
            return "该槽位使用的是内置角色（不在角色库），无法写回预设；已只改当前对局。"
        char.update(changes)
        library_store.save_character(char)
        return f"已写回角色预设「{char.get('name')}」。"

    def _after_change(self, role_id: str, *, reset_memory_window: bool = False) -> None:
        """改完阵容后落盘并广播；reset_memory_window=True 时重设压缩阈值（模型工具用）。"""
        session = self.ctx.session
        if reset_memory_window:
            record = _room_role_connection(session, role_id)
            if record is not None:
                session.memory.set_role_window(
                    role_id,
                    int(record.get("contextWindow") or 0),
                    float(record.get("compressionRatio") or 0),
                )
        session.persist()
        import asyncio

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # 测试同步调用（无事件循环）时只落盘
        asyncio.ensure_future(session.broadcast({"type": "game_update", **_snap(session)}))


def _room_role_connection(session, role_id: str) -> dict[str, Any] | None:
    from .room import _role_connection

    return _role_connection(session, role_id)


class SetRoleModelTool(_SetRoleTool):
    name = "set_role_model"
    description = (
        "给某个对局内角色指定文字连接（换模型）。默认只改当前对局；"
        "要求写回角色预设时总是出确认卡片。连接编号必须存在且是文字类。"
    )
    is_write = True
    auth = AUTH_ASK
    args_schema = SetRoleModelArgs

    def summarize(self, args: SetRoleModelArgs) -> str:
        suffix = "并写回预设" if args.writeToPreset else ""
        return f"设置角色 {args.roleId} 的模型为 {args.connectionId}{suffix}"

    def precheck(self, args: SetRoleModelArgs) -> str | None:
        if self._member(args.roleId) is None:
            return f"当前对局里没有角色：{args.roleId}"
        problem = _validate_text_connection(args.connectionId)
        if problem:
            return problem
        return None

    async def _run(self, args: SetRoleModelArgs) -> str:
        member = self._member(args.roleId)
        if member is None:
            return f"当前对局里没有角色：{args.roleId}"
        problem = _validate_text_connection(args.connectionId)
        if problem:
            return problem
        member["connectionId"] = args.connectionId
        note = ""
        if args.writeToPreset:
            note = self._write_back_preset(member, {"connectionId": args.connectionId})
        self._after_change(args.roleId, reset_memory_window=True)
        return f"角色 {args.roleId} 的文字连接已设为 {args.connectionId}（只影响当前对局）。{note}"


class SetRoleVoiceArgs(WriteArgs):
    roleId: str = Field(description="对局内角色 id（槽位，见快照的 cast/roles）")
    voiceId: str = Field(description="音色 id（list_voices；两代不通用）")
    generation: str = Field(default="", description="音色代际：3.0 / 2.0；留空取默认合成代际")
    writeToPreset: bool = Field(default=False, description="是否同时写回角色预设（总是出确认卡片）")


class SetRoleVoiceTool(_SetRoleTool):
    name = "set_role_voice"
    description = (
        "给某个对局内角色指定音色。默认只改当前对局；"
        "要求写回角色预设时总是出确认卡片。音色必须存在于音色目录。"
    )
    is_write = True
    auth = AUTH_ASK
    args_schema = SetRoleVoiceArgs

    def summarize(self, args: SetRoleVoiceArgs) -> str:
        suffix = "并写回预设" if args.writeToPreset else ""
        return f"设置角色 {args.roleId} 的音色为 {args.voiceId}{suffix}"

    def _resolve_generation(self, generation: str) -> str:
        if generation in ("3.0", "2.0"):
            return generation
        record = provider_store.default_connection("tts") if not generation else None
        if record is not None:
            return str(record.get("generation", "3.0"))
        return "3.0"

    def precheck(self, args: SetRoleVoiceArgs) -> str | None:
        if self._member(args.roleId) is None:
            return f"当前对局里没有角色：{args.roleId}"
        if voices_lib.find_voice(args.voiceId) is None:
            return f"音色不存在：{args.voiceId}（用 list_voices 查询）"
        return None

    async def _run(self, args: SetRoleVoiceArgs) -> str:
        member = self._member(args.roleId)
        if member is None:
            return f"当前对局里没有角色：{args.roleId}"
        if voices_lib.find_voice(args.voiceId) is None:
            return f"音色不存在：{args.voiceId}（用 list_voices 查询）"
        generation = self._resolve_generation(args.generation)
        voices = dict(member.get("voices") or {})
        voices[generation] = args.voiceId
        member["voices"] = voices
        note = ""
        if args.writeToPreset:
            note = self._write_back_preset(member, {"voices": voices})
        self._after_change(args.roleId)
        scope = "只影响当前对局"
        return f"角色 {args.roleId} 的 {generation} 代音色已设为 {args.voiceId}（{scope}）。{note}"


# ----------------------------- 对局干预与裁决（F-19） -----------------------------


class RetryFailedActionArgs(WriteArgs):
    pass


class RetryFailedActionTool(_Tool):
    name = "retry_failed_action"
    description = (
        "对局因「生成出错」暂停时，从当前行动者重新生成并恢复对局。"
        "其他原因的暂停一律拒绝。须用户要求。"
    )
    is_write = True
    auth = AUTH_ASK
    scope = SCOPE_IN_GAME
    args_schema = RetryFailedActionArgs

    def summarize(self, args: RetryFailedActionArgs) -> str:  # noqa: ARG002
        return "重试失败行动"

    def precheck(self, args: RetryFailedActionArgs) -> str | None:
        engine = self.ctx.session.engine
        if engine.status != "paused":
            return f"对局状态为 {engine.status}，没有失败的行动可重试。"
        if engine.pause_reason != "error":
            return f"对局因「{engine.pause_reason}」暂停，不是生成出错，不能重试。"
        return None

    async def _run(self, args: RetryFailedActionArgs) -> str:  # noqa: ARG002
        from .room import _advance_pipeline

        session = self.ctx.session
        engine = session.engine
        actor = engine.actor
        event = engine.resume()
        session.persist([event])
        await session.broadcast_events([event])
        await session.broadcast({"type": "game_update", **_snap(session)})
        await _advance_pipeline(session)  # 当前行动者不变，重新生成
        return f"已从行动者 {actor} 重新生成，对局继续。"


class SkipCurrentActionArgs(WriteArgs):
    reason: str = Field(default="", description="跳过原因（写入事件流）")


class SkipCurrentActionTool(_Tool):
    name = "skip_current_action"
    description = (
        "跳过当前行动：记为跳过（不算发言、不扣额度），行动权照常流转并照常评估阶段完成。"
        "裁决阶段不能跳过。须用户要求。"
    )
    is_write = True
    auth = AUTH_ASK
    scope = SCOPE_IN_GAME
    args_schema = SkipCurrentActionArgs

    def summarize(self, args: SkipCurrentActionArgs) -> str:
        return f"跳过当前行动（{args.reason or '无说明'}）"

    def precheck(self, args: SkipCurrentActionArgs) -> str | None:
        engine = self.ctx.session.engine
        if engine.status != "running":
            return f"对局状态为 {engine.status}，不能跳过行动。"
        if engine.waiting_hosting:
            return "正在等待主持回合，没有可跳过的行动。"
        if engine.actor is None or engine.actor == "conductor":
            return "裁决阶段不能跳过，可以结束对局。"
        return None

    async def _run(self, args: SkipCurrentActionArgs) -> str:
        from .room import _advance_pipeline, _void_uncommitted_speech

        session = self.ctx.session
        engine = session.engine
        # 被跳过角色还没提交的发言作废（在途生成、暂存），否则会记到下一位头上
        await _void_uncommitted_speech(session)
        events = engine.skip_action(reason=args.reason.strip() or "指挥家跳过")
        skipped = events[0].source
        completed = engine.waiting_hosting  # 先取状态：推进流水线可能跑完主持过渡
        session.persist(events)
        await session.broadcast_events(events)
        await session.broadcast({"type": "game_update", **_snap(session)})
        await _advance_pipeline(session)
        if completed:
            return f"已跳过 {skipped} 的行动；本阶段因此完成，等待主持过渡。"
        return f"已跳过 {skipped} 的行动，行动权已流转给 {engine.actor or '—'}。"


class SwitchStageArgs(WriteArgs):
    targetStageId: str = Field(
        default="",
        description="目标阶段 id（rules.stages）。留空＝等待主持时正常切到下一阶段；"
        "指定则跳到该阶段（中间阶段记为跳过），只能向前不能回退",
    )
    reason: str = Field(default="", description="提前/跳过的原因（写入事件流）")


class SwitchStageTool(_Tool):
    name = "switch_stage"
    description = (
        "切换阶段。正常切换（引擎已判定阶段完成、等待主持时）直接执行；"
        "提前或跳到后面的阶段须用户要求，且不能回退。原因写入事件流。"
    )
    is_write = True
    auth = AUTH_ASK
    scope = SCOPE_IN_GAME
    args_schema = SwitchStageArgs

    def summarize(self, args: SwitchStageArgs) -> str:
        if args.targetStageId:
            return f"切换阶段到 {args.targetStageId}"
        return "完成主持过渡，切换到下一阶段"

    def needs_confirm(self, args: SwitchStageArgs) -> bool:
        if not args.targetStageId:
            return False  # 正常切换直接执行
        return getattr(args, "basis", "conductor") != "user"

    def _target_index(self, stage_id: str) -> int | None:
        for i, st in enumerate(self.ctx.session.engine.rules.stages):
            if st.id == stage_id:
                return i
        return None

    def precheck(self, args: SwitchStageArgs) -> str | None:
        engine = self.ctx.session.engine
        if args.targetStageId:
            if engine.status != "running":
                return f"对局状态为 {engine.status}，不能切换阶段。"
            target = self._target_index(args.targetStageId)
            if target is None:
                return f"阶段不存在：{args.targetStageId}（见规则包的 stages）"
            if target <= engine.stage_index:
                return "不能回退到已进行过的阶段。"
            return None
        if not engine.waiting_hosting:
            return (
                "引擎未判定阶段完成（不在等待主持），不能直接切换；"
                "提前切换请指明目标阶段并说明原因。"
            )
        return None

    async def _run(self, args: SwitchStageArgs) -> str:
        from .room import _advance_pipeline, _void_uncommitted_speech

        session = self.ctx.session
        engine = session.engine
        if not args.targetStageId:
            # 正常切换：就地完成主持过渡（与自然流程同一段逻辑）
            from .room import _run_hosting

            await _run_hosting(session, engine.host_kind or "stage_end")
            stage = engine.stage()
            return f"主持过渡完成，已进入阶段 {stage.name if stage else '—'}。"
        target = self._target_index(args.targetStageId)
        if target is None:
            return f"阶段不存在：{args.targetStageId}"
        # 旧阶段还没提交的发言作废（在途生成、暂存），不把它带进新阶段
        await _void_uncommitted_speech(session)
        events = engine.force_switch_stage(target, reason=args.reason.strip())
        session.persist(events)
        await session.broadcast_events(events)
        await session.broadcast({"type": "game_update", **_snap(session)})
        # 新阶段由此开始推进（等待主持就跑主持过渡，否则给新行动者起生成）
        await _advance_pipeline(session)
        skipped = events[0].payload.get("skippedStages") or []
        stage = engine.stage()
        note = f"，跳过了 {len(skipped)} 个阶段" if skipped else ""
        return f"已切换到阶段「{stage.name if stage else '—'}」{note}，原因已写入事件流。"


class ProposeVerdictArgs(WriteArgs):
    winner: str = Field(description="胜方（阵营 id 或角色 id）")
    reason: str = Field(description="裁决理由（100 字内）")


class ProposeVerdictTool(_Tool):
    name = "propose_verdict"
    description = (
        "提出裁决（指挥家给出胜方与理由），生成裁决待确认卡片；只生成卡片，不宣布、不结束对局。"
        "只在裁决阶段（含裁决失败后的暂停）可用；已有未处理的裁决卡片时拒绝。"
    )
    is_write = True  # 直接执行：只生成待确认卡片
    scope = SCOPE_IN_GAME
    args_schema = ProposeVerdictArgs

    def summarize(self, args: ProposeVerdictArgs) -> str:
        return f"提出裁决：胜方 {args.winner}"

    def precheck(self, args: ProposeVerdictArgs) -> str | None:
        engine = self.ctx.session.engine
        stage = engine.stage()
        if stage is None or stage.action.kind != "conductor":
            return "只有裁决阶段可以提出裁决。"
        if engine.verdict and engine.verdict.status == "proposed":
            return "已有待确认的裁决卡片，等用户回应。"
        faction_ids = {f.id for f in engine.rules.factions}
        if args.winner not in faction_ids and engine.role(args.winner) is None:
            return f"胜方「{args.winner}」既不是阵营也不是角色。"
        if not args.reason.strip():
            return "裁决理由不能为空。"
        return None

    async def _run(self, args: ProposeVerdictArgs) -> str:
        from .room import propose_pending

        session = self.ctx.session
        engine = session.engine
        event = engine.propose_verdict(args.winner.strip(), args.reason.strip())
        pending_id = f"pending-{uuid.uuid4().hex[:12]}"
        game_store.save_pending(
            pending_id,
            session.game_id,
            PENDING_VERDICT,
            {"winner": args.winner.strip(), "reason": args.reason.strip()},
        )
        session.persist([event])
        await session.broadcast_events([event])
        await propose_pending(
            session,
            PENDING_VERDICT,
            {"winner": args.winner.strip(), "reason": args.reason.strip()},
            f"裁决：胜方 {args.winner.strip()}",
        )
        return f"已生成裁决待确认卡片（胜方 {args.winner.strip()}），等用户同意后才会宣布。"


class DeclareResultArgs(WriteArgs):
    pass


class DeclareResultTool(_Tool):
    name = "declare_result"
    description = (
        "宣布结果并结束对局。必须有「已同意、尚未宣布」的裁决记录，否则拒绝"
        "（与用户点同意后的自动宣布共用同一段逻辑）。"
    )
    is_write = True  # 直接执行，但受同意记录约束
    scope = SCOPE_IN_GAME
    args_schema = DeclareResultArgs

    def summarize(self, args: DeclareResultArgs) -> str:  # noqa: ARG002
        return "宣布结果并结束对局"

    def precheck(self, args: DeclareResultArgs) -> str | None:
        engine = self.ctx.session.engine
        if engine.status == "ended":
            return "对局已结束。"
        if not engine.verdict or engine.verdict.status != "confirmed":
            return "没有经用户同意的裁决，不能宣布结果。"
        return None

    async def _run(self, args: DeclareResultArgs) -> str:  # noqa: ARG002
        from .room import announce_verdict

        await announce_verdict(self.ctx.session)
        winner = (
            self.ctx.session.engine.verdict.winner if self.ctx.session.engine.verdict else ""
        ) or ""
        return f"已宣布结果（胜方 {winner}），对局结束。"


ALL_TOOL_CLASSES: list[type[_Tool]] = [
    ReadGuideTool,
    ListPresetsTool,
    GetPresetTool,
    ListCharactersTool,
    ValidateRulesTool,
    ListGamesTool,
    GetGameTool,
    GetGameEventsTool,
    ListServicesTool,
    ListVoicesTool,
    ListDirectivesTool,
    CreateTempCharacterTool,
    SaveCharacterPresetTool,
    UpdateCharacterPresetTool,
    DeleteCharacterPresetTool,
    CreateGameTool,
    CreateGameFromRulesTool,
    SavePresetTool,
    UpdatePresetTool,
    DeletePresetTool,
    StartGameTool,
    PauseGameTool,
    ResumeGameTool,
    EndGameTool,
    DeleteGameTool,
    RematchTool,
    SwitchGameTool,
    RetryFailedActionTool,
    SkipCurrentActionTool,
    SwitchStageTool,
    ProposeVerdictTool,
    DeclareResultTool,
    HostSpeechTool,
    SetDirectiveTool,
    ClearDirectiveTool,
    SetRoleModelTool,
    SetRoleVoiceTool,
    GenerateCharacterPortraitTool,
    GenerateBackgroundTool,
]


def build_conductor_tools(
    session: RoomSession, hub: RoomHub, *, authorized: bool = False
) -> tuple[dict[str, _Tool], list[dict[str, Any]]]:
    """构造工具映射与 bind_tools 用的 JSON Schema 列表。

    authorized=True：用户已同意，按卡片里记录的原始调用执行（跳过授权闸门）。
    """
    ctx = ConductorContext(session=session, hub=hub, authorized=authorized)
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
