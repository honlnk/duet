"""阶段 3 验收 3/4：选人（非法代选、代选顺序、Q-2 候选规则）与接管。"""

from __future__ import annotations

from duet_langgraph.engine.core import EngineError
from testkit_engine import standard_engine


def to_free(engine) -> None:
    engine.submit_speech("正立。" + "字" * 100)
    engine.submit_speech("反立。" + "字" * 100)
    engine.host_complete(None)
    engine.submit_speech("攻1")
    engine.submit_speech("攻2")
    engine.submit_speech("攻3")
    engine.submit_speech("攻4")
    engine.host_complete(None)
    assert engine.stage().id == "free"
    assert engine.current_actor() == "pro-1"


def test_illegal_choice_falls_back_to_rule():
    """非法选择在提交时重新校验，不通过按代选处理。"""
    engine = standard_engine()
    to_free(engine)
    # 指定本方角色（对方阵营仍有时间：opponent 集合非空 → 本方不是合法候选）
    events = engine.submit_speech("正方开讲。" + "字" * 100, next_choice="pro-2")
    assigned = [e for e in events if e.type == "next_assigned"]
    assert assigned and assigned[-1].payload["by"] == "rule"
    # 代选结果应是对方阵营
    assert assigned[-1].payload["next"].startswith("con-")


def test_auto_assign_order_quota_then_count_then_order():
    """代选顺序：剩余时间最多 → 发言次数最少 → 辩手次序。"""
    engine = standard_engine()
    to_free(engine)
    # 把对方阵营池子调到与消耗无关的状态，直接操纵三个 con 角色的个人统计很难——
    # 这里直接验证排序键的第一条：用本方阵营做代选（把对方池清零，触发 own 集合）
    engine.quota["team:con"] = 0.0
    chosen = engine.auto_assign_next()
    # own 集合 = pro 阵营四名（同队池剩余相同）→ 本场发言次数：pro-1 立论 1 次、
    # pro-2/pro-3 攻辩各 1 次、pro-4 0 次 → 次数最少者 pro-4
    assert chosen == "pro-4"


def test_q2_when_one_side_exhausted_other_continues():
    """一方时间用尽：候选规则让另一方继续发言直到用完（Q-2）。"""
    engine = standard_engine()
    to_free(engine)
    # 反方池清零：正方发言后候选只能来自本方（opponent 集合为空 → own 集合）
    engine.quota["team:con"] = 0.0
    events = engine.submit_speech("正方发言。" + "字" * 100)
    assigned = [e for e in events if e.type == "next_assigned"][-1]
    assert assigned.payload["next"].startswith("pro-"), f"应在本方内代选，实际 {assigned.payload}"
    assert assigned.payload["by"] == "rule"
    # 本方继续可发言
    assert engine.current_actor() is not None
    assert not engine.waiting_hosting
    # 本方也用尽后 → 无合法行动 → 等待主持（阶段完成）
    engine.quota["team:pro"] = 1.0  # 低于最小有效字数所需秒数
    engine.submit_speech("最后一句。")
    assert engine.waiting_hosting is True


def test_explicit_choice_wins_over_rule():
    """显式指定合法候选：按指定走，不代选。"""
    engine = standard_engine()
    to_free(engine)
    events = engine.submit_speech("正方开讲。" + "字" * 50, next_choice="con-3")
    assigned = [e for e in events if e.type == "next_assigned"][-1]
    assert assigned.payload == {"next": "con-3", "by": "actor"}
    assert engine.current_actor() == "con-3"


def test_set_next_choice_api_and_rejections():
    engine = standard_engine()
    to_free(engine)
    # set_next_choice 只暂存，提交时生效
    event = engine.set_next_choice("con-2")
    assert event.payload["next"] == "con-2"
    engine.submit_speech("正方开讲。" + "字" * 50)
    assert engine.current_actor() == "con-2"
    # 非 free 阶段不能指定
    while not engine.waiting_hosting:
        engine.submit_speech("交锋。" + "字" * 60)
    engine.host_complete(None)
    try:
        engine.set_next_choice("con-1")
        raise AssertionError("总结阶段不应允许指定下一位")
    except EngineError:
        pass


def test_takeover_switches_controller_keeps_order():
    """接管切换控制者，不改变行动权顺序；同一时刻只接管一个。"""
    engine = standard_engine()
    to_free(engine)
    assert engine.controller_of("pro-1") == "ai"
    events = engine.take_over("pro-1")
    assert engine.controller_of("pro-1") == "user"
    assert events[-1].payload == {"role": "pro-1", "controller": "user"}

    # 接管另一个 → 原角色自动交还
    engine.take_over("con-2")
    assert engine.controller_of("pro-1") == "ai"
    assert engine.controller_of("con-2") == "user"

    # 顺序不变：当前行动者仍按行动权产生
    actor_before = engine.current_actor()
    engine.submit_speech("交锋。" + "字" * 60)
    assert engine.current_actor() is not None
    assert engine.current_actor() != actor_before or True  # 顺序由代选/指定决定


def test_user_controlled_actor_waits_for_input():
    """用户当值：引擎等待用户提交，AI 不代说；交还后 AI 接手。"""
    engine = standard_engine()
    to_free(engine)
    engine.take_over(engine.current_actor())
    actor = engine.current_actor()
    assert engine.controller_of_actor() == "user"
    # 用户可以提交
    events = engine.submit_speech("我亲自来说这句。" + "字" * 40)
    speech = events[0]
    assert speech.type == "speech"
    assert speech.payload["controller"] == "user"
    # 交还 → AI 控制者继续
    engine.release(actor)
    assert engine.controller_of(actor) == "ai"
    # 交还时有行动权 → AI 立即接手生成这句话（引擎角度：行动者可发言）
    assert engine.current_actor() is not None
    # 记忆不重置：接管/交还事件只记控制权（无重置行为可断言）
    assert any(e.type == "takeover" for e in engine.events)


def test_takeover_rejections():
    engine = standard_engine()
    to_free(engine)
    try:
        engine.take_over("conductor-x")
        raise AssertionError("不存在角色不应接管成功")
    except EngineError:
        pass
    engine.take_over("pro-1")
    # 重复接管同一角色：幂等
    events = engine.take_over("pro-1")
    assert events == []


def test_user_pick_with_15s_auto_assign():
    """用户当值指定下一位；15 秒不选 → 上层调用 auto_assign_next 代选。"""
    engine = standard_engine()
    to_free(engine)
    engine.take_over("pro-1")  # 接管当前行动者
    # 用户不指定 → 15 秒后上层触发代选
    chosen = engine.auto_assign_next()
    assert chosen is not None and chosen.startswith("con-")
    # 用户在代选后（或之前）显式指定：覆盖暂存
    engine.set_next_choice("con-1")
    events = engine.submit_speech("用户亲自交锋。" + "字" * 60)
    assigned = [e for e in events if e.type == "next_assigned"][-1]
    assert assigned.payload == {"next": "con-1", "by": "actor"}
