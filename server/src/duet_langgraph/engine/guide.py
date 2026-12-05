"""规则包编写指南生成（计划 8.5）。

指南文本由规则包的格式定义自动生成（格式定义是唯一事实来源），
覆盖全部组件、字段、取值范围、事实清单与内置示例。指挥家读取本指南
后即可编写或修正规则包。
"""

from __future__ import annotations

import json
from typing import Any, Literal, get_args, get_origin, get_type_hints

from . import builtin
from .model import (
    FORMAT_VERSION,
    KNOWN_FACTS,
    KNOWN_OPS,
    CamelModel,
    ConductorRules,
    EndingRules,
    FreeAction,
    GameInfo,
    SequenceAction,
    SpeechDefaults,
    SpeechParams,
    TakeoverRules,
)


def _describe_type(tp: Any) -> str:
    """把类型注解翻成给模型看的取值说明。"""
    origin = get_origin(tp)
    if origin is None:
        if tp is str:
            return "字符串"
        if tp is bool:
            return "布尔"
        if tp in (int, float):
            return "数字"
        if tp is Any:
            return "任意 JSON 值"
        return getattr(tp, "__name__", str(tp))
    args = [a for a in get_args(tp) if a is not type(None)]
    if origin is Literal:
        return "取值：" + " / ".join(repr(a) for a in args)
    if origin is list:
        return f"数组，元素为{_describe_type(args[0]) if args else '任意'}"
    if origin is dict:
        return "JSON 对象"
    if all(isinstance(a, type) and issubclass(a, CamelModel) for a in args):
        return "其一：" + " / ".join(a.__name__ for a in args)
    return " / ".join(_describe_type(a) for a in args)


def _model_fields(model: type[CamelModel]) -> list[str]:
    """枚举模型字段：camelCase 名、类型说明、默认值、必填标记。"""
    hints = get_type_hints(model)
    lines = []
    for name, field_info in model.model_fields.items():
        camel = field_info.alias or name
        tp = hints.get(name, field_info.annotation)
        desc = _describe_type(tp)
        required = field_info.is_required()
        default = "" if required else f"（默认 {field_info.default!r}）"
        lines.append(f"- `{camel}`：{desc}{default}")
    return lines


def _section(model: type[CamelModel]) -> list[str]:
    return ["```", *_model_fields(model), "```", ""]


def generate_guide() -> str:
    """生成规则包编写指南全文。"""
    lines: list[str] = []
    add = lines.append

    add(f"# 规则包编写指南（格式版本 {FORMAT_VERSION}）")
    add("")
    add("规则包是一份 JSON，描述一场语言游戏的全部规则：游戏信息、发言参数、")
    add("阵营与角色、阶段与行动、指挥家权限、接管与结束。所有字段用 camelCase。")
    add("运行层只支持本指南列出的组件、字段、事实与取值；写入不支持的内容会被校验器拒绝。")
    add("")

    add("## 一、顶层结构")
    add("")
    add("```json")
    add(
        json.dumps(
            {
                "formatVersion": FORMAT_VERSION,
                "game": {"id": "游戏标识", "name": "游戏名称", "intro": "简介"},
                "speechDefaults": {"…": "默认发言参数（见第三节）"},
                "factions": [{"id": "阵营标识", "name": "阵营名称"}],
                "roles": [
                    {
                        "id": "角色标识",
                        "name": "角色名称",
                        "faction": "所属阵营",
                        "duty": "职责标签",
                    }
                ],
                "conductor": {"…": "指挥家权限（见第四节）"},
                "stages": [{"…": "阶段（见第八节）"}],
                "takeover": {"…": "接管（见第五节）"},
                "ending": {"…": "结束（见第六节）"},
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    add("```")
    add("")

    add("## 二、游戏信息（game）")
    add("")
    lines.extend(_section(GameInfo))

    add("## 三、默认发言参数（speechDefaults）")
    add("")
    lines.extend(_section(SpeechDefaults))

    add("## 四、指挥家权限（conductor）")
    add("")
    add("注意：`confirmBeforeDeclare` 恒为 true（宣布结果前必须经用户确认，不可关闭），")
    add("`canPlay` 恒为 false（指挥家不参赛）。")
    add("")
    lines.extend(_section(ConductorRules))

    add("## 五、接管（takeover）")
    add("")
    lines.extend(_section(TakeoverRules))

    add("## 六、结束（ending）")
    add("")
    lines.extend(_section(EndingRules))

    add("## 七、阵营与角色（factions / roles）")
    add("")
    add("- `factions`：数组，每项 `id`（小写字母/数字/连字符）与 `name`。")
    add(
        "- `roles`：数组，每项 `id`、`name`、`faction`（必须引用已定义阵营）、"
        "`duty`（职责标签，可空）。"
    )
    add("")

    add("## 八、阶段（stages）")
    add("")
    add(
        "阶段按数组顺序推进。每个阶段：`id`、`name`、`action`（三选一）、`completion`（完成条件）、"
    )
    add("`hostPrompt`（完成后主持切换时的提示）。最后一个阶段必须是 conductor（裁决）阶段。")
    add("")
    add("### sequence：固定顺序")
    add("")
    lines.extend(_section(SequenceAction))
    add("行动者按 `actors` 数组顺序发言，走完即评估完成条件（未写完成条件时走完即完成）。")
    add("")
    add("### free：自由行动（首位固定 + 当前行动者指定下一位）")
    add("")
    lines.extend(_section(FreeAction))
    add("`candidates` 是有序候选集合，取第一个非空集合：")
    add("")
    add("- `faction`：`opponent`（对方阵营）或 `own`（本方阵营，含自己）；")
    add("- `minQuotaSec`：候选人所属阵营剩余秒数必须大于该值。")
    add("")
    add("允许指定刚刚发言过的对手。所有候选集合为空时本阶段完成。")
    add("当前行动者指定下一位不额外消耗额度；未指定或指定非法时由规则代选：")
    add("所属阵营剩余时间最多者优先，其次本场发言次数最少者，再按辩手次序。")
    add("")
    add("### conductor：指挥家阶段（裁决）")
    add("")
    add("```json")
    add(json.dumps({"kind": "conductor", "visibility": "public"}, ensure_ascii=False))
    add("```")
    add("")
    add("行动者是指挥家：提出裁决（胜方与理由）→ 待用户确认 → 同意后宣布并结束。")
    add("没有经用户同意的裁决不能宣布（引擎层强制）。")
    add("")

    add("### 发言参数（speech，可覆盖默认值）")
    add("")
    lines.extend(_section(SpeechParams))
    add("额度规则：")
    add("")
    add("- 本次允许字数 = 向下取整（剩余秒数 × 每分钟允许字数 ÷ 60）；")
    add("- 本次实际扣减 = 实际展示字数 ÷ 每分钟允许字数 × 60 × 交锋系数；")
    add(
        "- 交锋系数只作用于 `crossCoefficient: true` 的阶段：第 n 句为 1 − 0.1×(n−1)，"
        "下限 0.5，换阶段重置；"
    )
    add("- 剩余秒数不超过 `lowQuotaRemindSec` 时产生一次提醒；")
    add("- 允许字数不足 `minEffectiveChars` 时跳过这一句（跳过事件），不消耗额度；")
    add("- 超限一律截断：优先在允许字数末尾 10% 范围内最近的句末标点收尾，否则硬截断。")
    add("")

    add("### 完成条件（completion）")
    add("")
    add("条件表达式，只有事实比较与组合，不执行脚本：")
    add("")
    add("```json")
    add(
        json.dumps(
            {
                "all": [
                    {"fact": "completedActions", "op": "ge", "value": 2},
                    {
                        "any": [
                            {"fact": "hasLegalAction", "op": "eq", "value": True},
                            {"fact": "factionsWithQuota", "op": "eq", "value": 0},
                        ]
                    },
                ],
                "not": {"fact": "verdictConfirmed", "op": "eq", "value": False},
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    add("```")
    add("")
    add("固定 sequence 阶段可省略完成条件（走完即完成）。")
    add("")

    add("### 可用事实清单")
    add("")
    for fact, desc in KNOWN_FACTS.items():
        add(f"- `{fact}`：{desc}")
    add("")
    add("### 比较符")
    add("")
    add("、".join(f"`{k}`（{v}）" for k, v in KNOWN_OPS.items()))
    add("")

    add("## 九、内置示例")
    add("")
    add("「四对四辩论 · 标准赛制」完整规则包如下（演示速战只有发言参数不同）：")
    add("")
    add("```json")
    add(json.dumps(builtin._base_package(builtin.STANDARD), ensure_ascii=False, indent=2))
    add("```")
    add("")
    return "\n".join(lines)
