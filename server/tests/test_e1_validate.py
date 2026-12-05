"""阶段 3 验收 6：校验器八项检查的反例用例；指南由格式定义生成并覆盖全部组件。"""

from __future__ import annotations

import copy

import pytest

from duet_langgraph.engine import builtin, guide
from duet_langgraph.engine.conditions import ConditionError, evaluate_condition
from duet_langgraph.engine.model import RulePackageError, parse_rule_package
from duet_langgraph.engine.validate import validate_rule_package
from testkit_engine import check_valid, standard_rules


def base() -> dict:
    return builtin._base_package(builtin.STANDARD)


def test_builtin_packages_valid():
    check_valid(base())
    check_valid(builtin._base_package(builtin.DEMO))


def test_item1_not_json_object():
    errs = validate_rule_package(["not", "a", "dict"])
    assert any("JSON 对象" in e for e in errs)


def test_item1_wrong_format_version():
    data = base()
    data["formatVersion"] = "duet-rules-v2"
    errs = validate_rule_package(data)
    assert any("duet-rules-v1" in e for e in errs)


def test_item2_missing_required():
    data = base()
    del data["stages"]
    errs = validate_rule_package(data)
    assert errs  # 结构缺失必须报错


def test_item2_empty_name_and_bad_id():
    data = base()
    data["game"]["name"] = ""
    data["game"]["id"] = "坏标识"
    errs = validate_rule_package(data)
    assert any("game.name" in e for e in errs)
    assert any("game.id" in e for e in errs)


def test_item3_unknown_field_rejected():
    data = base()
    data["stages"][0]["magicField"] = 1
    with pytest.raises(RulePackageError):
        parse_rule_package(data)


def test_item3_unknown_fact_and_op():
    data = base()
    data["stages"][0]["completion"] = {"fact": "moonPhase", "op": "gt", "value": 0.5}
    errs = validate_rule_package(data)
    assert any("moonPhase" in e for e in errs)

    data2 = base()
    data2["stages"][0]["completion"] = {"fact": "completedActions", "op": "approx", "value": 2}
    errs2 = validate_rule_package(data2)
    assert errs2, "未知比较符应被拒绝"


def test_item3_empty_condition_group():
    data = base()
    data["stages"][0]["completion"] = {"all": []}
    errs = validate_rule_package(data)
    assert any("空的条件组" in e for e in errs)


def test_item4_dangling_references():
    data = base()
    data["roles"][0]["faction"] = "ghost"
    errs = validate_rule_package(data)
    assert any("ghost" in e and "不存在" in e for e in errs)

    data2 = base()
    data2["stages"][0]["action"]["actors"] = ["nobody"]
    errs2 = validate_rule_package(data2)
    assert any("nobody" in e for e in errs2)

    data3 = base()
    data3["stages"][2]["action"]["first"] = "nobody"
    errs3 = validate_rule_package(data3)
    assert any("nobody" in e for e in errs3)


def test_item5_sequence_empty_and_free_no_candidates():
    data = base()
    data["stages"][0]["action"]["actors"] = []
    errs = validate_rule_package(data)
    assert any("固定序列为空" in e for e in errs)

    data2 = base()
    data2["stages"][2]["action"]["candidates"] = []
    errs2 = validate_rule_package(data2)
    assert any("至少需要一个候选集合" in e for e in errs2)


def test_item5_single_role_own_candidates_legal():
    """own 候选集合含自己：单角色自由行动合法（文档口径）。"""
    data = base()
    data["roles"] = [{"id": "solo", "name": "独辩", "faction": "pro", "duty": ""}]
    data["stages"][2]["action"]["first"] = "solo"
    data["stages"][0]["action"]["actors"] = ["solo"]
    data["stages"][1]["action"]["actors"] = ["solo"]
    data["stages"][3]["action"]["actors"] = ["solo"]
    check_valid(data)


def test_item6_invalid_numbers():
    data = base()
    data["stages"][0]["action"]["speech"]["seconds"] = 0
    errs = validate_rule_package(data)
    assert any("发言时长必须大于零" in e for e in errs)

    data2 = base()
    data2["stages"][0]["action"]["speech"]["charsPerMinute"] = 5000
    errs2 = validate_rule_package(data2)
    assert any("语速超出范围" in e for e in errs2)


def test_item7_no_path_to_end():
    data = base()
    del data["stages"][-1]  # 删掉裁决阶段
    errs = validate_rule_package(data)
    assert any("裁决" in e and "结束" in e for e in errs)

    data2 = base()
    data2["stages"].append(data2["stages"].pop(1))  # conductor 不在最后
    errs2 = validate_rule_package(data2)
    assert any("最后一个阶段必须是裁决" in e for e in errs2)

    data3 = base()
    del data3["stages"][2]["completion"]  # 自由行动没有完成条件
    errs3 = validate_rule_package(data3)
    assert any("无法到达结束" in e for e in errs3)


def test_item8_conductor_boundary_conflicts():
    data = base()
    data["conductor"]["confirmBeforeDeclare"] = False
    errs = validate_rule_package(data)
    assert any("不可关闭" in e for e in errs)

    data2 = base()
    data2["conductor"]["canPlay"] = True
    errs2 = validate_rule_package(data2)
    assert any("不能参赛" in e for e in errs2)


def test_stage_id_duplicate():
    data = base()
    data["stages"][1]["id"] = data["stages"][0]["id"]
    errs = validate_rule_package(data)
    assert any("标识重复" in e for e in errs)


def test_condition_evaluation_all_any_not():
    facts = {"completedActions": 2, "hasLegalAction": False, "factionsWithQuota": 0}
    cond = {
        "all": [
            {"fact": "completedActions", "op": "ge", "value": 2},
            {"not": {"fact": "hasLegalAction", "op": "eq", "value": True}},
        ]
    }
    assert evaluate_condition(cond, facts) is True
    facts2 = {**facts, "completedActions": 1}
    assert evaluate_condition(cond, facts2) is False
    any_cond = {"any": [{"fact": "completedActions", "op": "ge", "value": 3}]}
    assert evaluate_condition(any_cond, facts) is False
    with pytest.raises(ConditionError):
        evaluate_condition({"fact": "unknownFact", "op": "eq", "value": 1}, facts)


def test_faction_visibility_rule_package():
    """带阵营可见范围的合成规则包可解析、可校验（第七章：可见范围机制）。"""
    data = base()
    data["stages"][1]["action"]["visibility"] = "faction"
    check_valid(data)
    rules = standard_rules()
    assert rules.stages[0].action.visibility == "public"


def test_guide_generated_and_covers_components():
    text = guide.generate_guide()
    required = [
        "formatVersion",
        "game",
        "speechDefaults",
        "quotaOwner",
        "charsPerMinute",
        "conductor",
        "confirmBeforeDeclare",
        "candidates",
        "minQuotaSec",
        "completion",
        "hasLegalAction",
        "takeover",
        "ending",
        "conductor",
        "交锋系数",
        "规则代选",
    ]
    missing = [k for k in required if k not in text]
    assert not missing, f"指南缺少组件说明：{missing}"
    # 指南内嵌的内置示例本身是合法规则包
    start = text.index("```json", text.index("## 九、内置示例")) + len("```json\n")
    end = text.index("```", start)
    example = text[start:end]
    assert validate_rule_package(__import__("json").loads(example)) == []


def test_two_builtin_presets_differ_only_in_speech():
    std = builtin._base_package(builtin.STANDARD)
    demo = builtin._base_package(builtin.DEMO)
    assert copy.deepcopy(std["stages"]) != copy.deepcopy(demo["stages"])
    for i, (a, b) in enumerate(zip(std["stages"], demo["stages"], strict=True)):
        if a["action"].get("speech") is not None:
            continue  # 只有发言参数不同，其余部分必须一致
        assert a == b, f"非发言参数部分不应不同：阶段 {i}"
    assert std["roles"] == demo["roles"]
    assert std["factions"] == demo["factions"]
