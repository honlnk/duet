"""阶段 4 真模型冒烟：演示速战预设跑完开篇立论阶段（临时数据目录）。

用法（server/ 下，密钥取数据目录默认文字连接）::

    DATA_DIR=... uv run python scripts/real_speaker_smoke.py

流程：demo 引擎开场 → 正一/反一两句真实模型生成 → 提交引擎 →
断言两句发言事件非空、行动权推进、额度扣减。只打印文本与统计，不打印密钥。
"""

from __future__ import annotations

import asyncio
import os
import sys

if _data_dir := os.environ.get("DUET_DATA_DIR"):
    os.environ.setdefault("DATA_DIR", _data_dir)

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from duet_langgraph.ai import speaker  # noqa: E402
from duet_langgraph.engine import builtin  # noqa: E402
from duet_langgraph.engine.core import GameEngine  # noqa: E402
from duet_langgraph.memory.store import MemoryStore  # noqa: E402
from duet_langgraph.store import providers as provider_store  # noqa: E402


def default_text_record() -> dict:
    listing = provider_store.list_connections("text")
    default_id = listing["defaults"].get("text", "")
    if not default_id:
        raise SystemExit("缺少默认文字连接：请先在服务设置里配置并设为默认")
    record = provider_store.get_connection(default_id)
    if not record:
        raise SystemExit("默认文字连接不存在")
    return record


def make_llm(record: dict) -> speaker.LlmCall:
    import httpx

    async def call(messages, temperature, max_tokens, thinking):
        base = record.get("baseUrl", "").rstrip("/")
        api_key = record.get("apiKey", "")
        model = record.get("model", "")
        body: dict = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max(max_tokens, 2048),  # 思考模型需要余量
        }
        if thinking == "off":
            # 方舟 deepseek 系列：关闭思考
            body["chat_template_kwargs"] = {"thinking": False}
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json=body,
            )
        if resp.status_code >= 400:
            raise RuntimeError(f"上游 {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        text = data["choices"][0]["message"]["content"] or ""
        usage = data.get("usage") or {}
        input_tokens = int(usage.get("prompt_tokens") or 0)
        return text, {"input_tokens": input_tokens}

    return call


def brief_for(engine: GameEngine, role_id: str) -> speaker.RoleBrief:
    role = engine.role(role_id)
    quota = engine.allowed_chars_for(role_id)
    return speaker.RoleBrief(
        role_id=role_id,
        name=role.name,
        faction=role.faction,
        duty=role.duty,
        style="沉稳知性" if role.faction == "pro" else "亲切明朗",
        topic="人工智能的发展更应该优先考虑效率提升还是风险控制",
        stage_name=engine.stage().name,
        stage_task="完成开篇立论：亮明本方立场并给出主要论据",
        allowed_chars=quota,
        quota_left_sec=engine.quota_left(role_id),
    )


async def main_async() -> int:
    engine = GameEngine(builtin.builtin_package("demo"))
    engine.start()
    engine.host_complete("欢迎来到演示速战辩论现场。")
    record = default_text_record()
    llm = make_llm(record)
    memory = MemoryStore(
        context_window=256_000,
        compression_ratio=0.8,
        summarizer=lambda rid, text: "（冒烟测试不启用压缩）",
    )
    roles = [(r.id, r.name, r.faction) for r in engine.rules.roles]
    memory.set_audience(
        [rid for rid, _n, _f in roles],
        name_of=lambda rid: next(n for i, n, _f in roles if i == rid),
        faction_of=lambda rid: next(f for i, _n, f in roles if i == rid),
    )

    spoken = 0
    while not engine.waiting_hosting and spoken < 2:
        actor = engine.current_actor()
        assert actor is not None
        brief = brief_for(engine, actor)
        if memory.needs_compression(actor):
            memory.compress(actor)
        text, usage = await speaker.generate_speech(
            llm=llm,
            brief=brief,
            rules_name=engine.rules.game.name,
            history=memory.context_messages(actor),
            thinking="off",
        )
        events = engine.submit_speech(text)
        memory.commit_events(events)
        memory.record_usage(actor, speaker.parse_usage(usage))
        spoken += 1
        speech = events[0]
        preview = speech.payload["text"][:60]
        cost = speech.payload["costSec"]
        print(f"[{actor}] {speech.payload['chars']} 字（扣 {cost}s）：{preview}…")

    assert spoken == 2, "立论阶段应有两句发言"
    assert engine.waiting_hosting is True
    assert engine.quota["pro-1"] < 60.0 and engine.quota["con-1"] < 60.0
    stats_chars = [e.payload["chars"] for e in engine.events if e.type == "speech"]
    print(
        f"冒烟完成：两句立论 {stats_chars} 字，"
        f"额度 {engine.quota['pro-1']:.1f}/{engine.quota['con-1']:.1f}s"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async()))
