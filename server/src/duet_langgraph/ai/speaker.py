"""角色发言生成层（计划第七章，阶段 4）。

- 上下文组装：身份与表达风格、辩题与阵营职责、当前阶段与本次任务、允许字数与
  余额、生效中的编排指示（阶段 10 接入，先留槽位）、第一人称摘要、近期消息。
- 流式生成：模型参数由调用方传入（T-9），不写死在模型构造处。
- 失败重试：自动重试两次（共三次尝试），三次都失败抛 SpeechError，
  由上层暂停对局并保留行动权；引擎从不代写发言。
- 选人独立调用：与发言调用使用相同上下文（各自独立副本），结果互不污染。
- 输出约束写入提示词：只输出要说的内容，不带名字前缀、舞台指示或格式符号。
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3  # 首次 + 自动重试两次（计划 5.10）

# 发言生成层接收的异步 LLM 调用：
#   (messages, *, temperature, max_tokens, thinking) -> (text, usage)
# usage 含 input_tokens（用量估算锚点）。真实现由 ai/models 提供；测试注入假模型。
LlmCall = Callable[[list[dict[str, str]], int, int, str | None], Awaitable[tuple[str, Any]]]

# 选人调用接收的异步 LLM 入口（工具提交式，F-03）：
#   (messages, temperature, max_tokens, thinking, tools) -> assistant message dict
# message 含 content 与 tool_calls；测试注入假实现。
ToolLlmCall = Callable[
    [list[dict[str, str]], float, int, str | None, list[dict[str, Any]]], Awaitable[dict[str, Any]]
]

#: 选人调用的工具绑定：模型必须经 assign_next 工具提交选择
ASSIGN_NEXT_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "assign_next",
        "description": "指定下一位发言者。必须且只能从候选名单中选一位。",
        "parameters": {
            "type": "object",
            "properties": {"roleId": {"type": "string", "description": "下一位发言者的角色 id"}},
            "required": ["roleId"],
        },
    },
}


class SpeechError(Exception):
    """生成三次都失败（上层应暂停对局并保留行动权）。"""


@dataclass
class RoleBrief:
    """角色实时状态（每次发言前组装）。"""

    role_id: str
    name: str
    faction: str
    duty: str
    style: str  # 表达风格（角色预设）
    topic: str  # 辩题 / 本场目标
    stage_name: str
    stage_task: str  # 当前阶段的任务描述
    allowed_chars: int
    quota_left_sec: float
    public_duty: str = ""  # 公开角色定位（F-24：角色预设可选字段）
    remind_at_sec: float = 0.0  # 低额提醒线（F-08：余额 ≤ 此值时提示收尾）
    orchestrations: list[str] = field(default_factory=list)  # 占位：阶段 10 编排指示


def build_system_prompt(brief: RoleBrief, rules_name: str) -> str:
    identity = f"（{brief.faction}，职责：{brief.duty or '队员'}"
    if brief.public_duty:
        identity += f"，公开人设定位：{brief.public_duty}"
    identity += "）。"
    parts = [
        f"你是「{rules_name}」中的{brief.name}{identity}",
        f"你的表达风格：{brief.style or '自然、口语化'}。",
        f"本场目标：{brief.topic}",
        f"当前阶段：{brief.stage_name}。本阶段你的任务：{brief.stage_task}",
        f"本次发言最多 {brief.allowed_chars} 字"
        f"（当前可分配时间约 {brief.quota_left_sec:.0f} 秒）。",
    ]
    # 低额临时提醒（F-08）：余额 ≤ 提醒线时注入收尾要求；不写入角色记忆
    if 0 < brief.quota_left_sec <= brief.remind_at_sec:
        parts.append(
            f"⚠️ 你的剩余发言时间已不足 {brief.quota_left_sec:.0f} 秒，"
            "请在这一句内收尾，不要展开新的论证。"
        )
    if brief.orchestrations:
        parts.append("生效中的临时指示：" + "；".join(brief.orchestrations))
    parts.append(
        "只输出要说的内容本身：不带自己的名字前缀、不带舞台指示或格式符号、不超过允许字数。"
    )
    return "\n".join(parts)


def _messages_for(
    brief: RoleBrief,
    rules_name: str,
    history: list[dict[str, str]],
) -> list[dict[str, str]]:
    msgs: list[dict[str, str]] = [
        {"role": "system", "content": build_system_prompt(brief, rules_name)}
    ]
    msgs.extend(history)
    return msgs


async def generate_speech(
    *,
    llm: LlmCall,
    brief: RoleBrief,
    rules_name: str,
    history: list[dict[str, str]],
    temperature: float = 0.7,
    max_tokens: int | None = None,
    thinking: str | None = None,
) -> tuple[str, Any]:
    """生成一句发言：失败自动重试两次；三次都失败抛 SpeechError。

    max_tokens 缺省按允许字数给足余量（截断由引擎在提交点执行）。
    """
    messages = _messages_for(brief, rules_name, history)
    tokens = max_tokens if max_tokens is not None else brief.allowed_chars + 64
    last_error: Exception | None = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            text, usage = await llm(messages, temperature, tokens, thinking)
            if not text.strip():
                raise ValueError("空输出")
            return text, usage
        except Exception as e:  # noqa: BLE001 - 统一计数重试
            last_error = e
            logger.warning("[speaker] %s 第 %d 次生成失败：%s", brief.role_id, attempt + 1, e)
            if attempt < MAX_ATTEMPTS - 1:
                await asyncio.sleep(0)
    raise SpeechError(f"{brief.name} 连续 {MAX_ATTEMPTS} 次生成失败：{last_error}") from last_error


async def pick_next_candidate(
    *,
    llm: ToolLlmCall,
    brief: RoleBrief,
    rules_name: str,
    history: list[dict[str, str]],
    candidates: list[tuple[str, str]],  # (role_id, 名称)
    temperature: float = 0.2,
    thinking: str | None = "off",
) -> str | None:
    """选人独立调用（F-03，工具提交式）：与发言调用使用相同上下文（独立副本）。

    模型经「指定下一位」工具提交选择；未选择或提交了非法角色时重试一次，
    仍失败返回 None（上层按规则代选，比赛继续）。温度 0.2、关闭思考。
    """
    candidate_ids = [rid for rid, _name in candidates]
    messages = _messages_for(brief, rules_name, history)
    options = "、".join(f"{rid}（{name}）" for rid, name in candidates)
    messages = messages + [
        {
            "role": "user",
            "content": (
                f"你刚说完一句话。请调用 assign_next 工具，从以下角色中指定下一位发言者"
                f"（只能选其中一位）：\n{options}"
            ),
        }
    ]
    for _attempt in range(2):
        try:
            message = await llm(messages, temperature, 256, thinking, [ASSIGN_NEXT_TOOL_SCHEMA])
        except Exception as e:  # noqa: BLE001 - 调用失败不重试语义不同：由上层规则代选
            logger.warning("[speaker] %s 选人调用失败：%s", brief.role_id, e)
            return None
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            if function.get("name") not in (None, "", "assign_next"):
                continue
            chosen = _role_id_from_arguments(function.get("arguments"))
            if chosen in candidate_ids:
                return chosen
    return None


def _role_id_from_arguments(arguments: Any) -> str:
    """从工具调用参数里取 roleId（兼容 dict 与 JSON 字符串两种形态）。"""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (TypeError, ValueError):
            return ""
    if isinstance(arguments, dict):
        return str(arguments.get("roleId", "") or "")
    return ""


async def summarize_history(
    *,
    llm: LlmCall,
    role_name: str,
    transcript: str,
) -> str:
    """摘要调用：关闭思考、低温度（计划 7）。失败由上层兜底（不中断比赛）。"""
    messages = [
        {
            "role": "system",
            "content": (
                f"你是 {role_name}。请把下面这段比赛记录压缩成第一人称记忆摘要："
                "保留你说过的话的要点、别人对你的关键攻击与你的回应、当前局势。"
                "直接输出摘要本身。"
            ),
        },
        {"role": "user", "content": transcript},
    ]
    text, _usage = await llm(messages, 0.2, 512, "off")
    return text.strip()


def parse_usage(usage: Any) -> int:
    """从模型返回的 usage 里取输入 token 数（估算锚点），取不到按 0。"""
    if usage is None:
        return 0
    if isinstance(usage, dict):
        return int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    return int(getattr(usage, "input_tokens", 0) or getattr(usage, "prompt_tokens", 0))
