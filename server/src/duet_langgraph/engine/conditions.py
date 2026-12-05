"""受限条件表达式（计划 8.2：不执行脚本，只做事实比较与 all/any/not 组合）。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .model import KNOWN_FACTS, KNOWN_OPS, Condition, ConditionGroup, FactCompare


class ConditionError(Exception):
    """条件表达式引用了未知事实/操作符或结构不合法。"""


def _compare(op: str, left: Any, right: Any) -> bool:
    try:
        if op == "eq":
            return left == right
        if op == "ne":
            return left != right
        if op == "gt":
            return left > right
        if op == "ge":
            return left >= right
        if op == "lt":
            return left < right
        if op == "le":
            return left <= right
    except TypeError as e:
        raise ConditionError(f"事实值与比较值类型不可比（{left!r} {op} {right!r}）：{e}") from e
    raise ConditionError(f"未知比较符：{op}")


def _coerce(node: Any) -> Any:
    """把原始 dict 按形状收编为 FactCompare / ConditionGroup（嵌套字段是 Any 类型）。"""
    if isinstance(node, dict) and not isinstance(node, (FactCompare, ConditionGroup)):
        try:
            if "fact" in node:
                return FactCompare.model_validate(node)
            return ConditionGroup.model_validate(node)
        except Exception as e:  # noqa: BLE001
            raise ConditionError(f"条件结构不合法：{node!r}（{e}）") from e
    return node


def iter_conditions(cond: Any) -> list[FactCompare]:
    """展平收集全部 FactCompare（校验用）。"""
    out: list[FactCompare] = []

    def walk(node: Any) -> None:
        node = _coerce(node)
        if node is None:
            return
        if isinstance(node, FactCompare):
            out.append(node)
            return
        if isinstance(node, ConditionGroup):
            for sub in node.all_ or []:
                walk(sub)
            for sub in node.any_ or []:
                walk(sub)
            if node.not_ is not None:
                walk(node.not_)
            return
        raise ConditionError(f"不支持的条目结构：{type(node).__name__}")

    walk(cond)
    return out


def validate_condition(cond: Any) -> list[str]:
    """结构校验：未知事实 / 未知操作符 / 空组合。返回可读错误列表。"""
    errors: list[str] = []

    def walk(node: Any, path: str) -> None:
        node = _coerce(node)
        if node is None:
            return
        if isinstance(node, FactCompare):
            if node.fact not in KNOWN_FACTS:
                errors.append(f"{path}: 未知事实「{node.fact}」")
            if node.op not in KNOWN_OPS:
                errors.append(f"{path}: 未知比较符「{node.op}」")
            return
        if isinstance(node, ConditionGroup):
            subs = list(node.all_ or []) + list(node.any_ or [])
            if node.not_ is not None:
                subs.append(node.not_)
            if not subs:
                errors.append(f"{path}: 空的条件组（all/any/not 至少要有一项）")
            for i, sub in enumerate(node.all_ or []):
                walk(sub, f"{path}.all[{i}]")
            for i, sub in enumerate(node.any_ or []):
                walk(sub, f"{path}.any[{i}]")
            if node.not_ is not None:
                walk(node.not_, f"{path}.not")
            return
        errors.append(f"{path}: 不支持的条目结构 {type(node).__name__}")

    walk(cond, "（根）")
    return errors


def evaluate_condition(cond: Any, facts: dict[str, Any]) -> bool:
    """求值。facts 提供 KNOWN_FACTS 里声明的各项取值。"""

    def walk(node: Condition | dict | None) -> bool:
        node = _coerce(node)
        if node is None:
            return True
        if isinstance(node, FactCompare):
            if node.fact not in facts:
                raise ConditionError(f"求值缺少事实取值：{node.fact}")
            return _compare(node.op, facts[node.fact], node.value)
        if isinstance(node, ConditionGroup):
            if node.all_ is not None:
                return all(walk(sub) for sub in node.all_)
            if node.any_ is not None:
                return any(walk(sub) for sub in node.any_)
            if node.not_ is not None:
                return not walk(node.not_)
            return True
        raise ConditionError(f"不支持的条目结构：{type(node).__name__}")

    return walk(cond)


def make_fact_provider(**values: Any) -> Callable[[str], Any]:
    """构造简单的事实提供函数（测试用）。"""
    return lambda name: values[name]
