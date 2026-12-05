"""规则包契约模型（格式版本 duet-rules-v1，计划 8.1）。

本模块是规则包格式的唯一事实来源：校验器（validate.py）与编写指南
（guide.py）都从这里的定义派生，避免文档与能力脱节。

序列化约定：对外 JSON 一律 camelCase（与前端/规则包文件一致）。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

FORMAT_VERSION = "duet-rules-v1"

QuotaOwner = Literal["person", "team"]
ActionKind = Literal["sequence", "free", "conductor"]
Visibility = Literal["public", "faction", "role", "private"]
CompareOp = Literal["eq", "ne", "gt", "ge", "lt", "le"]


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


# ----------------------------- 条件表达式 -----------------------------

# 运行层支持的事实（计划 8.2）。取值由引擎在求值时提供。
KNOWN_FACTS: dict[str, str] = {
    "gameStatus": "对局状态：pending / running / paused / ended",
    "stageId": "当前阶段标识",
    "completedActions": "本阶段已完成行动数（含跳过）",
    "hasLegalAction": "本阶段是否还有合法行动（额度足以说出最小有效字数）",
    "factionsWithQuota": "剩余时间大于零的阵营数",
    "candidateFactionQuota": "候选人所属阵营的剩余秒数",
    "verdictConfirmed": "用户是否已确认裁决",
    "fixedSequenceCount": "当前阶段固定序列的角色数",
}

KNOWN_OPS: dict[str, str] = {
    "eq": "等于",
    "ne": "不等于",
    "gt": "大于",
    "ge": "大于等于",
    "lt": "小于",
    "le": "小于等于",
}


class FactCompare(CamelModel):
    """事实比较：{"fact": ..., "op": ..., "value": ...}"""

    fact: str
    op: CompareOp
    value: Any


class ConditionGroup(CamelModel):
    """组合条件：{"all": [...]} / {"any": [...]} / {"not": {...}}"""

    all_: list[Any] | None = Field(default=None, alias="all")
    any_: list[Any] | None = Field(default=None, alias="any")
    not_: Any | None = Field(default=None, alias="not")


Condition = FactCompare | ConditionGroup


# ----------------------------- 发言参数 -----------------------------


class SpeechParams(CamelModel):
    """一次行动的发言参数（覆盖规则包默认值）。"""

    quota_owner: QuotaOwner = "person"
    seconds: float  # person：每人固定时长；team：每队共享总量
    chars_per_minute: int = 240
    cross_coefficient: bool = False  # 自由辩论交锋系数（第 n 句 1-0.1(n-1)，下限 0.5）


# ----------------------------- 规则包各部分 -----------------------------


class GameInfo(CamelModel):
    id: str
    name: str
    intro: str = ""


class SpeechDefaults(CamelModel):
    quota_owner: QuotaOwner = "person"
    seconds: float = 180
    chars_per_minute: int = 240
    low_quota_remind_sec: float = 30
    min_effective_chars: int = 10
    over_limit: Literal["truncate"] = "truncate"
    empty_quota: Literal["skip"] = "skip"
    record_only_displayed: bool = True


class Faction(CamelModel):
    id: str
    name: str


class RoleSpec(CamelModel):
    id: str
    name: str
    faction: str
    duty: str = ""


class ConductorRules(CamelModel):
    """指挥家权限（宣布前确认不可关闭，计划 8.3 第 8 项）。"""

    hosts: bool = True
    can_modify_with_approval: bool = True
    can_play: bool = False  # 恒 false；写入 true 由校验器拒绝（8.3 第 8 项）
    verdict_mode: Literal["conductor"] = "conductor"
    confirm_before_declare: bool = True  # 恒 true；写入 false 由校验器拒绝


class CandidateSet(CamelModel):
    """有序候选集合：faction=opponent 取对方阵营，faction=own 取本方阵营；
    filter 为对「所属阵营剩余秒数」的过滤条件。取第一个非空集合。"""

    faction: Literal["opponent", "own"]
    min_quota_sec: float = 0  # 所属阵营剩余秒数的下限（> min_quota_sec）


class FreeAction(CamelModel):
    kind: Literal["free"]
    first: str  # 首位固定行动者
    candidates: list[CandidateSet] = Field(default_factory=list)
    speech: SpeechParams | None = None
    visibility: Visibility = "public"


class SequenceAction(CamelModel):
    kind: Literal["sequence"]
    actors: list[str]  # 固定顺序（含重复角色时按出现次序行动）
    speech: SpeechParams | None = None
    visibility: Visibility = "public"


class ConductorAction(CamelModel):
    kind: Literal["conductor"]
    visibility: Visibility = "public"


class Stage(CamelModel):
    id: str
    name: str
    action: SequenceAction | FreeAction | ConductorAction = Field(discriminator="kind")
    completion: Condition | None = None  # None：固定序列走完即完成
    host_prompt: str = ""  # 完成后主持切换时给指挥家的提示


class TakeoverRules(CamelModel):
    enabled: bool = True
    max_concurrent: int = 1
    effective_when: Literal["after_current"] = "after_current"  # 已开口的说完生效
    input_modes: list[Literal["text", "voice"]] = Field(default_factory=lambda: ["text"])


class EndingRules(CamelModel):
    read_only: bool = True
    summary_items: list[str] = Field(
        default_factory=lambda: ["winner", "verdictReason", "speechStats"]
    )
    rematch: Literal["same_rules"] = "same_rules"


class RulePackage(CamelModel):
    format_version: str = FORMAT_VERSION
    game: GameInfo
    speech_defaults: SpeechDefaults = Field(default_factory=SpeechDefaults)
    factions: list[Faction] = Field(default_factory=list)
    roles: list[RoleSpec] = Field(default_factory=list)
    conductor: ConductorRules = Field(default_factory=ConductorRules)
    stages: list[Stage] = Field(min_length=1)
    takeover: TakeoverRules = Field(default_factory=TakeoverRules)
    ending: EndingRules = Field(default_factory=EndingRules)


# ----------------------------- 解析 -----------------------------


class RulePackageError(Exception):
    """规则包不可解析或结构非法（带可读原因，供指挥家修正）。"""


def parse_rule_package(data: Any) -> RulePackage:
    """解析规则包 JSON（camelCase 或 snake_case 均可），失败抛可读原因。"""
    if not isinstance(data, dict):
        raise RulePackageError("规则包必须是 JSON 对象")
    version = data.get("formatVersion") or data.get("format_version")
    if version != FORMAT_VERSION:
        raise RulePackageError(
            f"格式版本必须是 {FORMAT_VERSION}，实际为 {version or '（缺失）'}"
        )
    try:
        return RulePackage.model_validate(data)
    except Exception as e:  # noqa: BLE001 - pydantic 错误转可读原因
        raise RulePackageError(_readable_validation_error(e)) from e


def _readable_validation_error(e: Exception) -> str:
    from pydantic import ValidationError

    if not isinstance(e, ValidationError):
        return str(e)
    parts: list[str] = []
    for err in e.errors()[:8]:
        loc = ".".join(str(x) for x in err["loc"])
        parts.append(f"{loc or '（根）'}: {err['msg']}")
    return "；".join(parts) or "结构不合法"
