"""阶段 3 引擎测试工具：构造规则包与便捷断言。"""

from __future__ import annotations

from typing import Any

from duet_langgraph.engine import builtin
from duet_langgraph.engine.core import GameEngine
from duet_langgraph.engine.model import RulePackage, parse_rule_package
from duet_langgraph.engine.validate import validate_rule_package


def standard_rules() -> RulePackage:
    return builtin.builtin_package("standard")


def standard_engine() -> GameEngine:
    """已 start、已过开场主持的标准引擎（actor=pro-1，opening 阶段）。"""
    engine = GameEngine(standard_rules())
    engine.start()
    engine.host_complete("欢迎来到辩论现场。")
    return engine


def demo_engine() -> GameEngine:
    engine = GameEngine(builtin.builtin_package("demo"))
    engine.start()
    engine.host_complete("开场。")
    return engine


def rules_from(data: dict[str, Any]) -> RulePackage:
    return parse_rule_package(data)


def events_of(engine: GameEngine, *types: str) -> list[str]:
    return [e.type for e in engine.events if not types or e.type in types]


def full_sequence(*event_types: str) -> list[str]:
    return list(event_types)


def assert_sequence(actual: list[str], expected: list[str]) -> None:
    """事件序断言：actual 里按顺序出现 expected（允许夹杂其他事件）。"""
    it = iter(actual)
    for want in expected:
        for got in it:
            if got == want:
                break
        else:
            raise AssertionError(f"事件序缺失 {want!r}；实际序列={actual}")


def check_valid(data: dict[str, Any]) -> None:
    errors = validate_rule_package(data)
    assert errors == [], f"应通过校验，实际错误：{errors}"
