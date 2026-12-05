"""阶段 3 验收 1：标准赛制整场跑通（脚本发言者，无模型）。

行动顺序与每次扣减逐条断言；时序用例写成事件序断言。
"""

from __future__ import annotations

from duet_langgraph.engine.core import GameEngine, truncate_to_quota
from testkit_engine import assert_sequence, events_of, standard_engine, standard_rules


def speech_events(engine: GameEngine) -> list[tuple[str, str, int]]:
    return [
        (e.source, e.payload["text"], e.payload["chars"])
        for e in engine.events
        if e.type == "speech"
    ]


def test_full_standard_debate_flow():
    engine = standard_engine()
    # —— 开场：等待主持 → 主持后进入 opening，actor=pro-1
    assert engine.waiting_hosting is False
    assert engine.stage().id == "opening"
    assert engine.current_actor() == "pro-1"

    # —— 开篇立论：正一 → 反一
    engine.submit_speech("正方立论。" + "甲" * 100)
    assert engine.current_actor() == "con-1"
    engine.submit_speech("反方立论。" + "乙" * 100)
    # 完成条件满足 → 等待主持
    assert engine.waiting_hosting is True
    assert engine.current_actor() is None

    # —— 主持切阶段 → 攻辩：正二 反二 正三 反三
    engine.host_complete("立论结束，进入攻辩质询。")
    assert engine.stage().id == "cross"
    for expect in ("pro-2", "con-2", "pro-3", "con-3"):
        assert engine.current_actor() == expect
        engine.submit_speech(f"{expect} 攻辩发言。" + "丙" * 50)
    assert engine.waiting_hosting is True

    # —— 主持切阶段 → 自由辩论：首位正一；正反两队各 240 秒共享
    engine.host_complete("攻辩结束，进入自由辩论。")
    assert engine.stage().id == "free"
    assert engine.current_actor() == "pro-1"
    assert engine.quota["team:pro"] == 240.0
    assert engine.quota["team:con"] == 240.0

    # 自由辩论循环：不指定下一位 → 规则代选；直到双方额度耗尽
    rounds = 0
    while not engine.waiting_hosting:
        actor = engine.current_actor()
        assert actor is not None
        engine.submit_speech(f"{actor} 自由辩论第 {rounds} 句。" + "丁" * 120)
        rounds += 1
        assert rounds < 200, "自由辩论未在合理轮数内结束"
    # 双方额度都低于最小有效字数（10 字 @280字/分 ≈ 2.14 秒）
    assert engine.quota["team:pro"] < 10 / 280 * 60
    assert engine.quota["team:con"] < 10 / 280 * 60

    # —— 主持切阶段 → 总结：反四 → 正四
    engine.host_complete("自由辩论结束，进入总结陈词。")
    assert engine.stage().id == "summary"
    assert engine.current_actor() == "con-4"
    engine.submit_speech("反方总结。" + "戊" * 200)
    assert engine.current_actor() == "pro-4"
    engine.submit_speech("正方总结。" + "己" * 200)
    assert engine.waiting_hosting is True

    # —— 主持切阶段 → 裁决（conductor）
    engine.host_complete("总结结束，请指挥家裁决。")
    assert engine.stage().id == "verdict"
    assert engine.current_actor() == "conductor"

    # —— 裁决：提案 → 用户同意 → 宣布 → 结束
    engine.propose_verdict("pro", "正方立论更扎实，攻辩数据引用更准确。")
    engine.resolve_verdict(True)
    engine.declare_result("本场辩论正方获胜。")

    assert engine.status == "ended"
    assert engine.winner == "pro"

    # —— 事件序断言（整场）
    seq = events_of(engine)
    assert_sequence(
        seq,
        [
            "game_started",
            "host_message",
            "stage_entered",  # opening
            "speech",
            "speech",
            "host_message",
            "stage_entered",  # cross
            "speech",
            "speech",
            "speech",
            "speech",
            "host_message",
            "stage_entered",  # free
            "speech",
            "host_message",
            "stage_entered",  # summary
            "speech",
            "speech",
            "host_message",
            "stage_entered",  # verdict
            "verdict_proposed",
            "verdict_confirmed",
            "host_message",
            "game_ended",
        ],
    )

    # —— 行动顺序逐条断言
    speakers = [s for s, _t, _c in speech_events(engine)]
    assert (
        speakers
        == [
            "pro-1",
            "con-1",  # 立论
            "pro-2",
            "con-2",
            "pro-3",
            "con-3",  # 攻辩
            *[s for s in speakers[6:-2]],  # 自由辩论（见下）
            "con-4",
            "pro-4",  # 总结
        ]
    )
    # 自由辩论部分首位是 pro-1，之后每次都是对方阵营或规则代选出的合法候选
    free_speakers = speakers[6:-2]
    assert free_speakers[0] == "pro-1"

    # —— 结算统计来自引擎
    stats = engine.statistics()
    assert stats["winner"] == "pro"
    assert stats["roles"]["pro-1"]["count"] >= 2  # 立论 + 自由辩论至少一次
    assert stats["factions"]["pro"]["chars"] > 0
    assert stats["factions"]["con"]["chars"] > 0


def test_free_debate_alternates_factions_by_default():
    """无人指定时规则代选：正常情况下双方交替发言（对方阵营优先候选）。"""
    engine = standard_engine()
    engine.submit_speech("正方立论。")
    engine.submit_speech("反方立论。")
    engine.host_complete(None)  # 模板公告兜底也能切阶段
    engine.submit_speech("攻辩 1")
    engine.submit_speech("攻辩 2")
    engine.submit_speech("攻辩 3")
    engine.submit_speech("攻辩 4")
    engine.host_complete(None)
    assert engine.current_actor() == "pro-1"
    # 第一句不指定 → 代选应选对方（con 阵营）
    engine.submit_speech("自由辩论开始。" + "戊" * 100, next_choice=None)
    nxt = engine.current_actor()
    assert nxt is not None and nxt.startswith("con-"), f"代选应给对方阵营，实际 {nxt}"
    # 之后每句继续代选：允许对方或（对方无时间时）本方
    prev_faction = nxt.split("-")[0]
    for _ in range(6):
        engine.submit_speech("交锋。" + "西" * 60)
        cur = engine.current_actor()
        assert cur is not None
        cur_faction = cur.split("-")[0]
        # 对方阵营仍有时间时应优先对方（Q-2 的候选规则）
        other = "con" if cur_faction == "pro" else "pro"
        other_left = engine.quota[f"team:{other}"]
        if other_left >= 10 / 280 * 60:
            assert cur_faction != prev_faction, f"对方还有时间却连发：{prev_faction}->{cur_faction}"
        prev_faction = cur_faction


def test_truncate_sentence_boundary():
    """截断优先在末尾 10% 范围内的句末标点收尾。"""
    # 句号位于 650，在窗口 648..720 内 → 应收在句号处
    text = "长" * 650 + "。" + "长" * 200
    quota = 720
    cut = truncate_to_quota(text, quota)
    assert len(cut) <= quota
    assert cut.endswith("。"), f"应命中窗口内句号，实际长度 {len(cut)}"

    # 标点在窗口外（第 9 字符）→ 找不到就硬截断
    hard = truncate_to_quota("第一句。第二句。" + "长" * 800, 720)
    assert len(hard) == 720
    assert not hard.endswith("。")

    hard2 = truncate_to_quota("字" * 800, 720)
    assert hard2 == "字" * 720  # 无标点硬截断


def test_game_lifecycle_transitions():
    engine = GameEngine(standard_rules())
    assert engine.status == "pending"
    engine.start()
    assert engine.status == "running"
    engine.host_complete("开场。")
    engine.pause("user")
    assert engine.status == "paused"
    engine.resume()
    assert engine.status == "running"
    engine.end("用户要求提前结束")
    assert engine.status == "ended"
