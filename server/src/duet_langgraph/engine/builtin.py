"""内置规则包（计划 8.4）：四对四辩论 · 标准赛制 / 演示速战。

两套预设只有发言参数不同，规则包其余部分一致。
"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

from .model import FORMAT_VERSION, RulePackage, parse_rule_package

# 标准赛制（计划 Q-1 / 5.6 表）
STANDARD = {
    "opening": {"quotaOwner": "person", "seconds": 180, "charsPerMinute": 240},
    "cross": {"quotaOwner": "person", "seconds": 60, "charsPerMinute": 260},
    "free": {"quotaOwner": "team", "seconds": 240, "charsPerMinute": 280, "crossCoefficient": True},
    "summary": {"quotaOwner": "person", "seconds": 180, "charsPerMinute": 240},
}

# 演示速战（约 7 分钟）
DEMO = {
    "opening": {"quotaOwner": "person", "seconds": 60, "charsPerMinute": 240},
    "cross": {"quotaOwner": "person", "seconds": 30, "charsPerMinute": 260},
    "free": {"quotaOwner": "team", "seconds": 60, "charsPerMinute": 280, "crossCoefficient": True},
    "summary": {"quotaOwner": "person", "seconds": 60, "charsPerMinute": 240},
}

PRESETS: dict[str, dict[str, Any]] = {"standard": STANDARD, "demo": DEMO}
PRESET_NAMES = {"standard": "四对四辩论 · 标准赛制", "demo": "四对四辩论 · 演示速战"}


def _base_package(preset: dict[str, Any]) -> dict[str, Any]:
    """四对四辩论的规则包骨架（行动顺序见计划 5.5）。preset 内嵌时必须深拷贝。"""
    import copy

    preset = copy.deepcopy(preset)
    return {
        "formatVersion": FORMAT_VERSION,
        "game": {
            "id": "debate-4v4",
            "name": "四对四辩论",
            "intro": (
                "正反双方各四名辩手，按立论、攻辩、自由辩论、总结四个阶段交锋，"
                "由指挥家主持并裁决胜负。"
            ),
        },
        "speechDefaults": {
            "quotaOwner": "person",
            "seconds": 180,
            "charsPerMinute": 240,
            "lowQuotaRemindSec": 30,
            "minEffectiveChars": 10,
            "overLimit": "truncate",
            "emptyQuota": "skip",
            "recordOnlyDisplayed": True,
        },
        "factions": [
            {"id": "pro", "name": "正方"},
            {"id": "con", "name": "反方"},
        ],
        "roles": [
            {"id": "pro-1", "name": "正方一辩", "faction": "pro", "duty": "立论"},
            {"id": "pro-2", "name": "正方二辩", "faction": "pro", "duty": "攻辩"},
            {"id": "pro-3", "name": "正方三辩", "faction": "pro", "duty": "攻辩"},
            {"id": "pro-4", "name": "正方四辩", "faction": "pro", "duty": "总结"},
            {"id": "con-1", "name": "反方一辩", "faction": "con", "duty": "立论"},
            {"id": "con-2", "name": "反方二辩", "faction": "con", "duty": "攻辩"},
            {"id": "con-3", "name": "反方三辩", "faction": "con", "duty": "攻辩"},
            {"id": "con-4", "name": "反方四辩", "faction": "con", "duty": "总结"},
        ],
        "conductor": {
            "hosts": True,
            "canModifyWithApproval": True,
            "canPlay": False,
            "verdictMode": "conductor",
            "confirmBeforeDeclare": True,
        },
        "stages": [
            {
                "id": "opening",
                "name": "开篇立论",
                "action": {
                    "kind": "sequence",
                    "actors": ["pro-1", "con-1"],
                    "visibility": "public",
                    "speech": preset["opening"],
                },
                "completion": {"all": [{"fact": "completedActions", "op": "ge", "value": 2}]},
                "hostPrompt": "开篇立论结束，进入攻辩质询。",
            },
            {
                "id": "cross",
                "name": "攻辩质询",
                "action": {
                    "kind": "sequence",
                    "actors": ["pro-2", "con-2", "pro-3", "con-3"],
                    "visibility": "public",
                    "speech": preset["cross"],
                },
                "completion": {"all": [{"fact": "completedActions", "op": "ge", "value": 4}]},
                "hostPrompt": "攻辩质询结束，进入自由辩论。",
            },
            {
                "id": "free",
                "name": "自由辩论",
                "action": {
                    "kind": "free",
                    "first": "pro-1",
                    "visibility": "public",
                    "speech": preset["free"],
                    "candidates": [
                        {"faction": "opponent", "minQuotaSec": 0},
                        {"faction": "own", "minQuotaSec": 0},
                    ],
                },
                "completion": {"all": [{"fact": "hasLegalAction", "op": "eq", "value": False}]},
                "hostPrompt": "自由辩论结束，进入总结陈词。",
            },
            {
                "id": "summary",
                "name": "总结陈词",
                "action": {
                    "kind": "sequence",
                    "actors": ["con-4", "pro-4"],
                    "visibility": "public",
                    "speech": preset["summary"],
                },
                "completion": {"all": [{"fact": "completedActions", "op": "ge", "value": 2}]},
                "hostPrompt": "总结陈词结束，进入指挥家裁决。",
            },
            {
                "id": "verdict",
                "name": "指挥家裁决",
                "action": {"kind": "conductor", "visibility": "public"},
                "completion": {"all": [{"fact": "verdictConfirmed", "op": "eq", "value": True}]},
                "hostPrompt": "",
            },
        ],
        "takeover": {
            "enabled": True,
            "maxConcurrent": 1,
            "effectiveWhen": "after_current",
            "inputModes": ["text", "voice"],
        },
        "ending": {
            "readOnly": True,
            "summaryItems": ["winner", "verdictReason", "speechStats"],
            "rematch": "same_rules",
        },
    }


def builtin_package(name: str) -> RulePackage:
    """按预设名（standard / demo）返回内置规则包。"""
    if name not in PRESETS:
        raise KeyError(f"未知内置预设：{name}")
    return parse_rule_package(_base_package(PRESETS[name]))


@lru_cache(maxsize=1)
def _builtin_json_cached() -> str:
    """内置规则包 JSON（供角色库播种与指挥家读取）。"""
    return json.dumps(
        {"standard": _base_package(STANDARD), "demo": _base_package(DEMO)},
        ensure_ascii=False,
        indent=2,
    )


def builtin_json() -> str:
    return _builtin_json_cached()
