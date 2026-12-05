"""阶段 3 验收 5/7/8：暂停恢复重启、主持缺位模板兜底、越权拒绝。"""

from __future__ import annotations

from duet_langgraph.engine.core import EngineError, GameEngine
from testkit_engine import assert_sequence, events_of, standard_engine


def reach_free(engine) -> None:
    engine.submit_speech("正立。")
    engine.submit_speech("反立。")
    engine.host_complete(None)
    engine.submit_speech("攻1")
    engine.submit_speech("攻2")
    engine.submit_speech("攻3")
    engine.submit_speech("攻4")
    engine.host_complete(None)


def test_pause_resume_with_staged_preserved():
    engine = standard_engine()
    reach_free(engine)
    # 暂停：冻结（引擎状态保持）
    engine.pause("user")
    assert engine.status == "paused"
    assert engine.current_actor() is None  # 暂停时不产出行动者
    frozen_quota = dict(engine.quota)
    frozen_stage = engine.stage_index
    # 继续后从冻结点接着进行；现场保留
    engine.resume()
    assert engine.status == "running"
    assert engine.quota == frozen_quota
    assert engine.stage_index == frozen_stage
    assert engine.current_actor() is not None
    seq = events_of(engine, "game_paused", "game_resumed", "game_started")
    assert_sequence(seq, ["game_started", "game_paused", "game_resumed"])
    assert engine.events[-2].payload["reason"] == "user"


def test_restart_marks_paused_with_reason():
    """服务重启：进行中的对局恢复后转为暂停，原因「服务中断」；事件流保留。"""
    engine = standard_engine()
    reach_free(engine)
    snap = engine.snapshot()
    event_count = len(snap.events)

    restored = GameEngine(engine.rules)
    restored.restore(snap, mark_interrupted=True)
    assert restored.status == "paused"
    assert restored.pause_reason == "server_restart"
    assert len(restored.events) == event_count + 1  # 多一条暂停事件
    assert restored.events[-1].payload["reason"] == "server_restart"
    # 恢复后继续：额度、阶段、行动者现场一致
    restored.resume()
    assert restored.current_actor() == "pro-1"
    assert restored.quota["team:pro"] == snap.quota["team:pro"]


def test_snapshot_roundtrip_mid_speech():
    engine = standard_engine()
    engine.submit_speech("正立。" + "字" * 100)
    snap = engine.snapshot()
    restored = GameEngine(engine.rules)
    restored.restore(snap)
    assert restored.current_actor() == "con-1"
    restored.submit_speech("反立。" + "字" * 100)
    assert restored.waiting_hosting is True


def test_host_absent_template_fallback():
    """主持缺位（模型失败）：模板公告照常推进并记录错误（计划 5.3.5）。"""
    engine = standard_engine()
    engine.submit_speech("正立。")
    engine.submit_speech("反立。")
    assert engine.waiting_hosting is True
    events = engine.host_complete(None, error="模型调用失败")
    kinds = [e.type for e in events]
    assert "error" in kinds  # 错误写入事件记录
    assert "host_message" in kinds
    host = [e for e in events if e.type == "host_message"][0]
    assert "攻辩" in host.payload["text"]  # 模板公告取自 hostPrompt
    assert engine.stage().id == "cross"  # 照常推进


def test_declare_without_confirmation_rejected():
    """越权：没有同意记录不能宣布结果（验收 8）。"""
    engine = standard_engine()
    reach_free(engine)
    while engine.stage().id != "verdict":
        if engine.waiting_hosting:
            engine.host_complete(None)
        else:
            engine.submit_speech("交锋。" + "字" * 60)
    assert engine.stage().id == "verdict"
    # 未提案就宣布
    try:
        engine.declare_result("宣布正方胜")
        raise AssertionError("没有裁决不应能宣布")
    except EngineError as e:
        assert "同意" in str(e)
    # 提案但未确认就宣布
    engine.propose_verdict("pro", "正方更优。")
    try:
        engine.declare_result("宣布正方胜")
        raise AssertionError("未确认不应能宣布")
    except EngineError as e:
        assert "同意" in str(e)
    # 不同意后也不能宣布
    engine.resolve_verdict(False, user_note="我不同意")
    try:
        engine.declare_result("宣布正方胜")
        raise AssertionError("被否决的裁决不应能宣布")
    except EngineError:
        pass


def test_verdict_rejection_reproposal_flow():
    """不同意（可带意见）→ 重新裁决 → 同意 → 宣布。"""
    engine = standard_engine()
    reach_free(engine)
    while engine.stage().id != "verdict":
        if engine.waiting_hosting:
            engine.host_complete(None)
        else:
            engine.submit_speech("交锋。" + "字" * 60)
    engine.propose_verdict("pro", "正方更优。")
    events = engine.resolve_verdict(False, user_note="反方总结更好")
    assert events[-1].type == "verdict_rejected"
    assert events[-1].payload["note"] == "反方总结更好"
    # 重新提案（带意见后的新裁决）
    engine.propose_verdict("con", "反方总结以情动人。")
    engine.resolve_verdict(True)
    engine.declare_result("反方获胜。")
    assert engine.status == "ended"
    assert engine.winner == "con"
    seq = events_of(
        engine, "verdict_proposed", "verdict_rejected", "verdict_confirmed", "game_ended"
    )
    assert_sequence(
        seq,
        [
            "verdict_proposed",
            "verdict_rejected",
            "verdict_proposed",
            "verdict_confirmed",
            "game_ended",
        ],
    )


def test_verdict_proposal_validations():
    engine = standard_engine()
    reach_free(engine)
    # 裁决阶段之外不能提案
    try:
        engine.propose_verdict("pro", "不行")
        raise AssertionError("非裁决阶段不应能提案")
    except EngineError:
        pass
    while engine.stage().id != "verdict":
        if engine.waiting_hosting:
            engine.host_complete(None)
        else:
            engine.submit_speech("交锋。" + "字" * 60)
    # 胜方必须是阵营或角色
    try:
        engine.propose_verdict("martians", "不存在的一方")
        raise AssertionError("未知胜方不应能提案")
    except EngineError:
        pass


def test_hosting_requires_waiting_state():
    engine = standard_engine()
    try:
        engine.host_complete("乱入的主持")
        raise AssertionError("非等待主持时不应能完成主持")
    except EngineError:
        pass


def test_speech_submission_rejections():
    engine = standard_engine()
    # 待开始状态不能提交
    fresh = GameEngine(engine.rules)
    try:
        fresh.submit_speech("抢跑")
        raise AssertionError("待开始不应能提交发言")
    except EngineError:
        pass
    # 暂停状态不能提交
    engine.pause("user")
    try:
        engine.submit_speech("暂停中发言")
        raise AssertionError("暂停不应能提交发言")
    except EngineError:
        pass
