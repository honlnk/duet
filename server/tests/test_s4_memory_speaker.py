"""阶段 4 验收：角色记忆与模型接入（全部用假模型，不调真实服务）。

1. 两个角色对同一事件形成不同视角。
2. 推到窗口 80% 只压缩该角色；可多次压缩；关键信息保留。
3. 选人调用与发言调用同上下文、互不污染。
4. 生成失败重试两次，三次失败暂停并保留行动权；没有代写。
5. 输出超限截断、未展示部分不入库；空输出按失败处理。
"""

from __future__ import annotations

import asyncio

import pytest

from duet_langgraph.ai.speaker import (
    RoleBrief,
    SpeechError,
    generate_speech,
    pick_next_candidate,
)
from duet_langgraph.engine.core import GameEngine
from duet_langgraph.memory.store import MemoryStore
from testkit_engine import standard_engine


def make_brief(role_id: str, name: str, chars: int = 200) -> RoleBrief:
    return RoleBrief(
        role_id=role_id,
        name=name,
        faction="pro",
        duty="立论",
        style="沉稳",
        topic="人工智能发展应优先考虑效率还是风险",
        stage_name="开篇立论",
        stage_task="陈述本方立场",
        allowed_chars=chars,
        quota_left_sec=60,
    )


# ----------------------------- 验收 1：视角 -----------------------------


def test_two_roles_different_perspectives():
    engine = standard_engine()
    memory = MemoryStore()
    roles = [(r.id, r.name, r.faction) for r in engine.rules.roles]
    memory.set_audience(
        [rid for rid, _n, _f in roles],
        name_of=lambda rid: next(n for i, n, _f in roles if i == rid),
        faction_of=lambda rid: next(f for i, _n, f in roles if i == rid),
    )

    events = engine.submit_speech("我认为效率优先才能造福更多人。")
    memory.commit_events(events)

    mine = memory.memory_of("pro-1")
    assert len(mine.messages) == 1
    assert mine.messages[0].role == "assistant"
    assert mine.messages[0].content == "我认为效率优先才能造福更多人。"

    other = memory.memory_of("con-1")
    assert other.messages[0].role == "user"
    assert other.messages[0].content == "正方一辩：我认为效率优先才能造福更多人。"

    # 主持发言（公开）进全体角色记忆
    engine.submit_speech("反方回应。")
    engine.host_complete("立论结束，进入攻辩。")
    memory.commit_events(engine.events[-3:])
    assert any("主持人：立论结束" in m.content for m in memory.memory_of("pro-1").messages)
    assert any("主持人：立论结束" in m.content for m in memory.memory_of("con-2").messages)


def test_faction_visibility_memory():
    """阵营可见范围的发言只进同阵营记忆（第七章合成规则包口径）。"""

    from duet_langgraph.engine import builtin

    data = builtin._base_package(builtin.STANDARD)
    data["stages"][0]["action"]["visibility"] = "faction"
    rules = __import__(
        "duet_langgraph.engine.model", fromlist=["parse_rule_package"]
    ).parse_rule_package(data)
    engine = GameEngine(rules)
    engine.start()
    engine.host_complete("开场。")
    memory = MemoryStore()
    roles = [(r.id, r.name, r.faction) for r in rules.roles]
    memory.set_audience(
        [rid for rid, _n, _f in roles],
        name_of=lambda rid: next(n for i, n, _f in roles if i == rid),
        faction_of=lambda rid: next(f for i, _n, f in roles if i == rid),
    )
    events = engine.submit_speech("本阵营内部的机密立论。")
    memory.commit_events(events)
    # 同阵营可见
    assert any("机密立论" in m.content for m in memory.memory_of("pro-2").messages)
    # 对方不可见
    assert not any("机密立论" in m.content for m in memory.memory_of("con-1").messages)


# ----------------------------- 验收 2：压缩 -----------------------------


def test_compress_single_role_only():
    memory = MemoryStore(
        context_window=1000,
        compression_ratio=0.8,  # 阈值 800 tokens
        summarizer=lambda rid, text: f"【{rid}的摘要】之前说过很多话。",
        protect_recent=4,
    )
    roles = [(r.id, r.name, r.faction) for r in standard_engine().rules.roles]
    memory.set_audience(
        [rid for rid, _n, _f in roles],
        name_of=lambda rid: next(n for i, n, _f in roles if i == rid),
        faction_of=lambda rid: next(f for i, _n, f in roles if i == rid),
    )

    # pro-1 推到阈值以上；con-1 只留少量
    for i in range(30):
        memory._append("pro-1", "user", "x" * 40)  # 30 × 40 = 1200 chars → 超 800
        if i < 5:
            memory._append("con-1", "user", "y" * 40)  # 200 < 800 不触发
    assert memory.needs_compression("pro-1") is True
    assert memory.needs_compression("con-1") is False

    # 只压缩 pro-1
    assert memory.compress("pro-1") is True
    mem = memory.memory_of("pro-1")
    assert len(mem.messages) == 4  # 只留近期 4 条
    assert mem.summary.startswith("【pro-1的摘要】")
    assert mem.compress_count == 1
    # con-1 未动
    assert len(memory.memory_of("con-1").messages) == 5
    assert memory.memory_of("con-1").summary == ""

    # 可再次压缩（再次推高后）
    memory._append("pro-1", "user", "z" * 900)
    assert memory.compress("pro-1") is True
    assert memory.memory_of("pro-1").compress_count == 2
    # 摘要叠加（旧摘要 + 新摘要）
    assert memory.memory_of("pro-1").summary.count("【pro-1的摘要】") == 2


def test_compress_keeps_recent_and_summary_used_in_context():
    memory = MemoryStore(
        context_window=1000,
        compression_ratio=0.8,
        summarizer=lambda rid, text: "对手攻击了我的数据来源。",
        protect_recent=2,
    )
    memory.set_audience(["a", "b"], name_of=lambda rid: rid, faction_of=lambda rid: "")
    for _ in range(10):
        memory._append("a", "user", "历史" * 10)
    memory._append("a", "assistant", "最近的回应一")
    memory._append("a", "assistant", "最近的回应二")
    assert memory.compress("a") is True
    msgs = memory.context_messages("a")
    assert msgs[0]["role"] == "system"
    assert "对手攻击了我的数据来源" in msgs[0]["content"]
    contents = [m["content"] for m in msgs[1:]]
    assert contents == ["最近的回应一", "最近的回应二"]  # 近期消息保留


def test_summarizer_failure_keeps_memory_intact():
    def boom(rid: str, text: str) -> str:
        raise RuntimeError("模型挂了")

    memory = MemoryStore(summarizer=boom, protect_recent=2)
    memory.set_audience(["a"], name_of=lambda rid: rid, faction_of=lambda rid: "")
    for _ in range(6):
        memory._append("a", "user", "内容" * 10)
    assert memory.compress("a") is False  # 失败不中断
    assert len(memory.memory_of("a").messages) == 6  # 记忆原样


# ----------------------------- 验收 3：选人独立调用 -----------------------------


def _tool_message(role_id: str) -> dict:
    return {
        "content": "",
        "tool_calls": [
            {"function": {"name": "assign_next", "arguments": f'{{"roleId": "{role_id}"}}'}}
        ],
    }


def test_pick_next_uses_same_context_independent_copy():
    calls: list[list[dict[str, str]]] = []

    async def fake_llm(messages, temperature, max_tokens, thinking):
        calls.append([dict(m) for m in messages])
        return "这是一句发言。", {"input_tokens": 100}

    async def fake_pick_llm(messages, temperature, max_tokens, thinking, tools):
        calls.append([dict(m) for m in messages])
        return _tool_message("con-2")

    brief = make_brief("pro-1", "正方一辩")
    history = [{"role": "user", "content": "正方一辩：先前的话。"}]
    text, usage = asyncio.run(
        generate_speech(llm=fake_llm, brief=brief, rules_name="四对四辩论", history=history)
    )
    pick = asyncio.run(
        pick_next_candidate(
            llm=fake_pick_llm,
            brief=brief,
            rules_name="四对四辩论",
            history=history,
            candidates=[("con-1", "反方一辩"), ("con-2", "反方二辩")],
        )
    )
    assert text == "这是一句发言。"
    assert pick == "con-2"
    # 两次调用共用同一上下文（system + history）
    assert calls[0][: len(history) + 1] == calls[1][: len(history) + 1]
    # 选人调用在尾部追加了自己的指令，不污染发言调用的消息
    assert len(calls[1]) == len(calls[0]) + 1


def test_pick_next_unparsable_returns_none():
    async def fake_pick_llm(messages, temperature, max_tokens, thinking, tools):
        return {"content": "我觉得吧，随便谁都可以。", "tool_calls": []}

    pick = asyncio.run(
        pick_next_candidate(
            llm=fake_pick_llm,
            brief=make_brief("pro-1", "正方一辩"),
            rules_name="四对四辩论",
            history=[],
            candidates=[("con-1", "反方一辩")],
        )
    )
    assert pick is None


# ----------------------------- 验收 4：失败重试与暂停 -----------------------------


def test_retry_twice_then_success():
    attempts = {"n": 0}

    async def flaky(messages, temperature, max_tokens, thinking):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("网络抖动")
        return "第三次成功。", {"input_tokens": 50}

    text, usage = asyncio.run(
        generate_speech(llm=flaky, brief=make_brief("pro-1", "正一"), rules_name="辩论", history=[])
    )
    assert text == "第三次成功。"
    assert attempts["n"] == 3


def test_three_failures_raise_speech_error():
    async def always_fail(messages, temperature, max_tokens, thinking):
        raise RuntimeError("服务不可用")

    with pytest.raises(SpeechError, match="连续 3 次"):
        asyncio.run(
            generate_speech(
                llm=always_fail, brief=make_brief("pro-1", "正一"), rules_name="辩论", history=[]
            )
        )


def test_three_failures_pause_game_and_keep_actor():
    """生成三次失败 → 上层暂停对局并保留行动权；引擎不代写。"""

    async def always_fail(messages, temperature, max_tokens, thinking):
        raise RuntimeError("服务不可用")

    engine = standard_engine()
    actor = engine.current_actor()
    try:
        asyncio.run(
            generate_speech(
                llm=always_fail,
                brief=make_brief(actor, "当前发言者"),
                rules_name=engine.rules.game.name,
                history=[],
            )
        )
        raise AssertionError("应抛 SpeechError")
    except SpeechError:
        pass
    # 上层处置：暂停并保留行动权
    engine.pause("error")
    assert engine.status == "paused"
    assert engine.pause_reason == "error"
    # 行动权保留：恢复后仍是该角色
    engine.resume()
    assert engine.current_actor() == actor
    # 没有代写：事件流里没有这一句的发言事件
    assert not [
        e
        for e in engine.events
        if e.type == "speech" and e.payload.get("text", "").startswith(("辩论", "抱歉", "我来替"))
    ]


# ----------------------------- 验收 5：截断与空输出 -----------------------------


def test_over_limit_truncated_and_rest_not_stored():
    """输出超限：引擎提交点截断，未展示部分不入事件、不入记忆、不扣额度。"""
    engine = standard_engine()
    memory = MemoryStore()
    roles = [(r.id, r.name, r.faction) for r in engine.rules.roles]
    memory.set_audience(
        [rid for rid, _n, _f in roles],
        name_of=lambda rid: next(n for i, n, _f in roles if i == rid),
        faction_of=lambda rid: next(f for i, _n, f in roles if i == rid),
    )
    raw_output = "开讲。" + "冗" * 900  # 904 字 > 允许 720
    events = engine.submit_speech(raw_output)
    speech = events[0]
    assert speech.payload["chars"] <= 720
    assert speech.payload["truncated"] is True
    # 未展示部分不入库（事件里只有截断后的文本）
    assert "冗" * 900 not in speech.payload["text"]
    memory.commit_events(events)
    stored = memory.memory_of("pro-1").messages[0].content
    assert len(stored) <= 724  # 截断后文本（含他人视角前缀另算）
    # 额度只按展示字数扣
    assert engine.quota["pro-1"] < 180.0


def test_empty_output_treated_as_failure():
    async def empty(messages, temperature, max_tokens, thinking):
        return "  ", None

    with pytest.raises(SpeechError):
        asyncio.run(
            generate_speech(
                llm=empty, brief=make_brief("pro-1", "正一"), rules_name="辩论", history=[]
            )
        )


# ----------------------------- 用量估算 -----------------------------


def test_usage_estimate_and_compression_trigger():
    memory = MemoryStore(context_window=1000, compression_ratio=0.8)
    memory.set_audience(["a"], name_of=lambda rid: rid, faction_of=lambda rid: "")
    memory.record_usage("a", input_tokens=700)
    memory._append("a", "user", "新" * 50)
    assert memory.estimate_tokens("a") == 750
    assert memory.needs_compression("a") is False
    memory._append("a", "user", "新" * 60)  # 810 > 800
    assert memory.needs_compression("a") is True
