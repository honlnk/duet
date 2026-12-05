"""阶段 3 验收 2：额度——允许字数公式、截断、30 秒提醒、不足 10 字跳过、交锋系数、换阶段重置。"""

from __future__ import annotations

from duet_langgraph.engine.core import (
    allowed_chars,
    cross_coefficient,
    speech_cost,
)
from testkit_engine import standard_engine


def test_allowed_chars_formula():
    assert allowed_chars(180, 240) == 720  # 立论首次最多可说 720 字
    assert allowed_chars(60, 260) == 260  # 攻辩 260 字
    assert allowed_chars(240, 280) == 1120  # 自由辩论 1120 字
    assert allowed_chars(60, 240) == 240  # 速战立论 240 字
    assert allowed_chars(2.2, 240) == 8  # 不足 10 字
    assert allowed_chars(0, 240) == 0


def test_speech_cost_formula():
    # 实际扣减 = 字数 ÷ 语速 × 60 × 系数
    assert speech_cost(240, 240, 1.0) == 60.0
    assert speech_cost(280, 280, 0.5) == 30.0
    assert speech_cost(10, 240, 1.0) == 2.5


def test_cross_coefficient_decay_and_floor():
    values = [cross_coefficient(n) for n in range(1, 8)]
    assert values == [1.0, 0.9, 0.8, 0.7, 0.6, 0.5, 0.5]  # 递减到 0.5 下限


def test_quota_deduction_with_team_pool():
    """自由辩论按队伍共享池扣减，交锋系数逐句递减。"""
    engine = standard_engine()
    engine.submit_speech("正立。")
    engine.submit_speech("反立。")
    engine.host_complete(None)
    engine.submit_speech("攻1")
    engine.submit_speech("攻2")
    engine.submit_speech("攻3")
    engine.submit_speech("攻4")
    engine.host_complete(None)
    assert engine.quota["team:pro"] == 240.0

    # 第一句：120 字 @280 × 1.0 = 25.714s
    engine.submit_speech("字" * 120)
    assert engine.quota["team:pro"] == 240.0 - speech_cost(120, 280, 1.0)
    left_1 = engine.quota["team:pro"]

    # 第二句由代选产生的反方发言：交锋系数 0.9（本阶段第 2 句），扣反方共享池
    assert engine.current_actor() is not None
    engine.submit_speech("字" * 100)
    cost2 = speech_cost(100, 280, 0.9)
    assert engine.quota["team:pro"] == left_1  # 正方池不变
    assert engine.quota["team:con"] == 240.0 - cost2

    # 换阶段后 cross_n 重置（进入 summary 后系数从 1.0 重新开始）
    while not engine.waiting_hosting:
        engine.submit_speech("交锋。" + "字" * 50)
    engine.host_complete(None)
    assert engine.stage().id == "summary"
    engine.submit_speech("总结。" + "字" * 180)
    speech = [e for e in engine.events if e.type == "speech"][-1]
    assert speech.payload["coeff"] == 1.0
    # 「总结。」+180 字 = 183 字 @240 × 1.0 = 45.75s
    assert engine.quota["con-4"] == 180.0 - speech_cost(183, 240, 1.0)


def test_low_quota_reminder_once_after_speech():
    engine = standard_engine()
    engine.submit_speech("正立。")
    engine.submit_speech("反立。")
    engine.host_complete(None)
    engine.submit_speech("攻1")
    engine.submit_speech("攻2")
    engine.submit_speech("攻3")
    engine.submit_speech("攻4")
    engine.host_complete(None)
    # 自由辩论每队 240s。说 47s 以上才低于 30s 提醒线。
    # 第一句 240 字 @280×1.0 = 51.4s → 剩 188.6s，无提醒
    engine.submit_speech("字" * 240)
    reminders = [e for e in engine.events if e.type == "quota_reminder"]
    assert reminders == []
    # 继续交替发言直到正方池剩余 ≤30s：提醒恰好出现一次
    reminders = []
    for _ in range(20):
        if engine.waiting_hosting:
            break
        engine.submit_speech("字" * 200)  # 200 字 @280 ≈ 42.9s/句
        reminders = [e for e in engine.events if e.type == "quota_reminder"]
        if reminders:
            break
    assert len(reminders) == 1
    pool = min(v for k, v in engine.quota.items() if k.startswith("team:"))
    assert pool <= 30


def test_below_min_chars_skipped():
    """允许字数不足 10 字：跳过事件，不消耗额度，不产生发言。"""
    engine = standard_engine()
    engine.submit_speech("正立。")
    engine.submit_speech("反立。")
    engine.host_complete(None)
    engine.submit_speech("攻1")
    engine.submit_speech("攻2")
    engine.submit_speech("攻3")
    engine.submit_speech("攻4")
    engine.host_complete(None)
    # 把自由辩论两队池子压到允许字数 <10 字（<10/280*60 = 2.143s）
    engine.quota["team:pro"] = 2.0
    engine.quota["team:con"] = 2.0
    before_speeches = len([e for e in engine.events if e.type == "speech"])
    events = engine.submit_speech("这句话应该被跳过。")
    skipped = [e for e in events if e.type == "speech_skipped"]
    assert skipped and skipped[0].payload["quota"] < 10
    assert engine.quota["team:pro"] == 2.0  # 额度未消耗
    assert len([e for e in engine.events if e.type == "speech"]) == before_speeches
    # 跳过也算一次行动，随后完成条件（无合法行动）触发等待主持
    assert engine.waiting_hosting is True


def test_over_limit_truncated_in_submit():
    """提交超限发言：截断到允许字数，只扣展示部分的额度。"""
    engine = standard_engine()
    # 立论允许 720 字；提交 800 字（含窗口内句号）
    content = "长" * 650 + "。" + "长" * 200
    events = engine.submit_speech(content)
    speech = events[0]
    assert speech.type == "speech"
    assert speech.payload["chars"] <= 720
    assert speech.payload["truncated"] is True
    # 扣减按展示字数：651 字 @240 = 162.75s → 剩 180-162.75
    assert engine.quota["pro-1"] == 180.0 - speech_cost(651, 240, 1.0)
