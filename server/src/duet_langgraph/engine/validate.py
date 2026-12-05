"""规则包校验器（计划 8.3：八项检查，每项都有反例测试）。

返回结构化错误列表（可读中文 + 字段定位），供指挥家修正规则包。
校验通过返回空列表。
"""

from __future__ import annotations

import re
from typing import Any

from .conditions import iter_conditions, validate_condition
from .model import (
    FORMAT_VERSION,
    FreeAction,
    RulePackage,
    RulePackageError,
    SequenceAction,
    parse_rule_package,
)

_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def validate_rule_package(data: Any) -> list[str]:
    """校验规则包 JSON，返回错误列表（空列表 = 通过）。"""
    errors: list[str] = []

    # 1. JSON 可解析 + 结构合法（含格式版本）
    try:
        rules: RulePackage | None = parse_rule_package(data)
    except RulePackageError as e:
        return [f"解析失败：{e}"]

    assert rules is not None

    faction_ids = [f.id for f in rules.factions]
    role_ids = [r.id for r in rules.roles]
    stage_ids = [st.id for st in rules.stages]

    # 2. 必填内容与类型（标识可读性、角色数量下限等）
    if not rules.game.id or not _ID_RE.match(rules.game.id):
        errors.append("game.id 缺失或格式非法（应为小写字母/数字/连字符）")
    if not rules.game.name:
        errors.append("game.name 不能为空")
    for f in rules.factions:
        if not _ID_RE.match(f.id) or not f.name:
            errors.append(f"阵营「{f.id}」标识格式非法或名称为空")
    for r in rules.roles:
        if not _ID_RE.match(r.id) or not r.name:
            errors.append(f"角色「{r.id}」标识格式非法或名称为空")
    if len(rules.roles) < 1:
        errors.append("至少需要一名角色")
    for st in rules.stages:
        if not _ID_RE.match(st.id) or not st.name:
            errors.append(f"阶段「{st.id}」标识格式非法或名称为空")

    # 3. 没有使用运行层不支持的组件、字段、事实或参数
    #    （pydantic extra=forbid 已挡住未知字段；这里校验条件表达式与取值范围）
    for st in rules.stages:
        cond_errors = validate_condition(st.completion)
        errors.extend(f"阶段「{st.id}」完成条件{e}" for e in cond_errors)
        sp = getattr(st.action, "speech", None)
        if sp is not None:
            if sp.seconds <= 0:
                errors.append(f"阶段「{st.id}」发言时长必须大于零")
            if not (1 <= sp.chars_per_minute <= 2000):
                errors.append(f"阶段「{st.id}」语速超出范围（1～2000 字/分）")
    if not (1 <= rules.speech_defaults.chars_per_minute <= 2000):
        errors.append("默认语速超出范围（1～2000 字/分）")
    if rules.speech_defaults.seconds <= 0:
        errors.append("默认发言时长必须大于零")
    if rules.speech_defaults.min_effective_chars < 1:
        errors.append("最小有效字数必须不小于 1")
    if rules.speech_defaults.low_quota_remind_sec < 0:
        errors.append("低额度提醒秒数不能为负")

    # 4. 角色、阵营、阶段、行动的引用都存在
    faction_set = set(faction_ids)
    role_set = set(role_ids)
    for r in rules.roles:
        if r.faction not in faction_set:
            errors.append(f"角色「{r.id}」所属阵营「{r.faction}」不存在")
    for st in rules.stages:
        a = st.action
        if isinstance(a, SequenceAction):
            for actor in a.actors:
                if actor not in role_set:
                    errors.append(f"阶段「{st.id}」固定序列引用了不存在的角色「{actor}」")
        elif isinstance(a, FreeAction):
            if a.first not in role_set:
                errors.append(f"阶段「{st.id}」首位行动者「{a.first}」不存在")
            for cs in a.candidates:
                if cs.faction not in ("opponent", "own"):
                    errors.append(f"阶段「{st.id}」候选集合的阵营取值非法：{cs.faction}")
            if not a.candidates:
                errors.append(f"阶段「{st.id}」自由行动至少需要一个候选集合")
        if st.completion is not None:
            for c in iter_conditions(st.completion):
                if c.fact == "candidateFactionQuota" and not isinstance(a, FreeAction):
                    errors.append(
                        f"阶段「{st.id}」完成条件使用了 candidateFactionQuota，"
                        "但该阶段不是自由行动"
                    )

    duplicated = {sid for sid in stage_ids if stage_ids.count(sid) > 1}
    errors.extend(f"阶段「{sid}」标识重复" for sid in sorted(duplicated))

    # 5. 每个阶段都能获得合法行动者
    for st in rules.stages:
        a = st.action
        if isinstance(a, SequenceAction) and not a.actors:
            errors.append(f"阶段「{st.id}」固定序列为空，没有行动者")
        if isinstance(a, FreeAction):
            first_role = next((r for r in rules.roles if r.id == a.first), None)
            if first_role is None:
                continue  # 已在第 4 项报过
            if not any(
                r.faction != first_role.faction or r.id == first_role.id
                for r in rules.roles
            ):
                errors.append(f"阶段「{st.id}」首位行动者没有任何可指定的候选对象")

    # 6. 资源与数值有效：交锋系数由固定公式保证（下限 0.5 ≤ 基数 1）；
    #    时长与语速已在第 3 项覆盖

    # 7. 阶段与对局存在可到达的结束路径
    conductor_stage_ids = [st.id for st in rules.stages if st.action.kind == "conductor"]
    if not conductor_stage_ids:
        errors.append("没有裁决（conductor）阶段，对局无法正常结束")
    elif rules.stages[-1].action.kind != "conductor":
        errors.append("最后一个阶段必须是裁决（conductor）阶段，否则对局无法结束")
    for st in rules.stages[:-1]:
        if st.completion is None and isinstance(st.action, SequenceAction):
            pass  # 固定序列走完即完成，可到达下一阶段
        if st.completion is None and not isinstance(st.action, SequenceAction):
            errors.append(
                f"阶段「{st.id}」既没有完成条件也不是固定序列，无法到达结束"
            )

    # 8. 指挥家权限不与产品授权边界冲突
    if not rules.conductor.confirm_before_declare:
        errors.append("宣布结果前必须经用户确认，不可关闭")
    if rules.conductor.can_play:
        errors.append("指挥家不能参赛")
    if not rules.conductor.hosts and rules.conductor.verdict_mode == "conductor":
        errors.append("裁决方式为指挥家裁决时，主持职责不可关闭")

    return errors


def assert_valid(data: Any) -> RulePackage:
    """校验并返回解析后的规则包；有错误时抛 RulePackageError（可读原因合并）。"""
    errors = validate_rule_package(data)
    if errors:
        raise RulePackageError("；".join(errors))
    assert isinstance(data, dict)
    return parse_rule_package(data)


def validate_or_raise_version(data: Any) -> None:
    if isinstance(data, dict):
        version = data.get("formatVersion") or data.get("format_version")
        if version != FORMAT_VERSION:
            raise RulePackageError(f"格式版本必须是 {FORMAT_VERSION}，实际为 {version!r}")
