"""角色记忆库（计划第七章，阶段 4 重写——与 v2 的旧 memory/ 无关）。

- 每个角色在每个对局里有独立的消息历史：自己的发言记为自己说的话（assistant），
  可见的其他内容记为带说话人名字前缀的外部输入（user）。
- 提交发言时按事件可见范围写入相关角色的记忆。
- 容量压缩按角色独立判断：用量估算 = 上一次模型返回的输入 token 数 + 新增字符数；
  超过窗口 × 触发比例时压缩该角色（只压这一个），近期消息受保护，
  身份/规则/当前任务/关键事实由实时状态提供、不依赖摘要。
- 摘要用该角色自己的模型（关思考、低温度），失败不中断比赛。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

logger = logging.getLogger(__name__)

# 默认上下文窗口与压缩触发比例（计划 9.1：文字连接可配置，缺省 256K / 0.8）
DEFAULT_CONTEXT_WINDOW = 256_000
DEFAULT_COMPRESSION_RATIO = 0.8

# 压缩时保留的近期消息条数下限（近期消息受保护）
PROTECTED_RECENT = 8


@dataclass
class MemoryMessage:
    role: Literal["user", "assistant"]
    content: str
    chars: int = 0


@dataclass
class RoleMemory:
    """单个角色的记忆：消息历史 + 第一人称摘要 + 用量估算。"""

    messages: list[MemoryMessage] = field(default_factory=list)
    summary: str = ""
    last_summarized_count: int = 0
    # 用量估算：上一次模型返回的输入 token 数；新增内容按字符数累加为保守估计
    est_input_tokens: int = 0
    pending_chars: int = 0
    compress_count: int = 0


class MemoryStore:
    """一场对局的全体角色记忆。

    audience 由 set_audience 登记全部角色 id；归属查询（name_of / faction_of）
    在写入时由调用方注入，本模块不依赖引擎类型。
    """

    def __init__(
        self,
        *,
        context_window: int = DEFAULT_CONTEXT_WINDOW,
        compression_ratio: float = DEFAULT_COMPRESSION_RATIO,
        summarizer: Callable[[str, str], str] | None = None,
        protect_recent: int = PROTECTED_RECENT,
    ) -> None:
        self.context_window = context_window
        self.compression_ratio = compression_ratio
        # 按角色的窗口覆盖（F-24）：角色自带连接时取连接的窗口与压缩比
        self._role_windows: dict[str, tuple[int, float]] = {}
        # 摘要器：(角色名, 待压缩文本) -> 摘要文本；None 时压缩只做丢弃
        self.summarizer = summarizer
        self.protect_recent = protect_recent
        self._memories: dict[str, RoleMemory] = {}
        self._audience_ids: list[str] = []
        self._name_of: Callable[[str], str] = lambda rid: rid
        self._faction_of: Callable[[str], str] = lambda rid: ""

    def set_audience(
        self,
        role_ids: list[str],
        name_of: Callable[[str], str],
        faction_of: Callable[[str], str],
    ) -> None:
        """登记对局角色与名字/阵营查询。"""
        self._audience_ids = list(role_ids)
        self._name_of = name_of
        self._faction_of = faction_of

    def memory_of(self, role_id: str) -> RoleMemory:
        if role_id not in self._memories:
            self._memories[role_id] = RoleMemory()
        return self._memories[role_id]

    # ----------------------------- 写入 -----------------------------

    def _append(self, role_id: str, role: Literal["user", "assistant"], content: str) -> None:
        mem = self.memory_of(role_id)
        mem.messages.append(MemoryMessage(role=role, content=content, chars=len(content)))
        mem.pending_chars += len(content)

    def commit_events(self, events: list[Any]) -> None:
        """把引擎产出的事件写入各角色记忆（按可见范围，计划 7）。

        - speech：发言者记为自己说的；可见的其他角色记为「名字：内容」；
          faction 可见的事件只进同阵营角色记忆。
        - host_message：公开的进全体角色记忆（作为外部输入）。
        - speech_skipped / quota_reminder / next_assigned 等不进长期记忆。
        """
        for e in events:
            if e.type == "speech":
                text = str(e.payload.get("text", ""))
                self._append(e.source, "assistant", text)
                line = f"{self._name_of(e.source)}：{text}"
                for role_id in self._audience_for(e.visibility):
                    if role_id == e.source:
                        continue
                    self._append(role_id, "user", line)
            elif e.type == "host_message":
                line = f"主持人：{e.payload.get('text', '')}"
                for role_id in self._audience_for(e.visibility):
                    self._append(role_id, "user", line)

    def _audience_for(self, visibility: str) -> list[str]:
        if visibility == "public":
            return list(self._audience_ids)
        if visibility.startswith("faction:"):
            target = visibility.split(":", 1)[1]
            return [rid for rid in self._audience_ids if self._faction_of(rid) == target]
        if visibility.startswith("role:"):
            return [visibility.split(":", 1)[1]]
        return []  # private 不进角色记忆

    # ----------------------------- 用量与压缩 -----------------------------

    def record_usage(self, role_id: str, input_tokens: int) -> None:
        """记录一次模型返回的输入 token 数（用量估算的锚点）。"""
        mem = self.memory_of(role_id)
        mem.est_input_tokens = input_tokens
        mem.pending_chars = 0

    def estimate_tokens(self, role_id: str) -> int:
        """保守估算：上次真实输入 token 数 + 之后新增内容按字符估算。"""
        mem = self.memory_of(role_id)
        return mem.est_input_tokens + mem.pending_chars

    def set_role_window(self, role_id: str, context_window: int, compression_ratio: float) -> None:
        """登记某角色实际使用连接的窗口与压缩比（F-24：阈值按角色取）。

        没登记的角色沿用构造时的默认值（256K / 0.8）。
        """
        if context_window > 0 and 0 < compression_ratio <= 1:
            self._role_windows[role_id] = (int(context_window), float(compression_ratio))

    def _threshold_for(self, role_id: str) -> float:
        default = (self.context_window, self.compression_ratio)
        window, ratio = self._role_windows.get(role_id, default)
        return window * ratio

    def needs_compression(self, role_id: str) -> bool:
        # 「达到阈值即压缩」（F-24/F-21：测试口径按预计用量恰好到阈值触发）
        return self.estimate_tokens(role_id) >= self._threshold_for(role_id)

    def compress(self, role_id: str, *, keep_recent: int | None = None) -> bool:
        """压缩单个角色的记忆（只压这一个，可多次执行）。

        保留近期 `keep_recent`（缺省 protect_recent）条消息，其余交给摘要器
        产出第一人称摘要；摘要失败返回 False 且不改动记忆（不中断比赛）。
        """
        mem = self.memory_of(role_id)
        keep = keep_recent if keep_recent is not None else self.protect_recent
        if len(mem.messages) <= keep:
            return False
        old_part = mem.messages[:-keep]
        digest = ""
        if self.summarizer is not None:
            try:
                digest = self.summarizer(role_id, self._transcript(old_part))
            except Exception as e:  # noqa: BLE001 - 摘要失败不中断比赛
                logger.warning("[memory] 角色 %s 摘要失败：%s", role_id, e)
                return False
        self._apply_compression(role_id, old_part, digest, keep)
        return True

    async def compress_async(
        self,
        role_id: str,
        *,
        summarize: Callable[[str, str], Awaitable[str]],
        keep_recent: int | None = None,
    ) -> bool:
        """异步摘要版压缩（房间流水线用：摘要是一次模型调用）。"""
        mem = self.memory_of(role_id)
        keep = keep_recent if keep_recent is not None else self.protect_recent
        if len(mem.messages) <= keep:
            return False
        old_part = mem.messages[:-keep]
        try:
            digest = (await summarize(role_id, self._transcript(old_part))).strip()
        except Exception as e:  # noqa: BLE001 - 摘要失败不中断比赛
            logger.warning("[memory] 角色 %s 摘要失败：%s", role_id, e)
            return False
        if not digest:
            return False
        self._apply_compression(role_id, old_part, digest, keep)
        return True

    @staticmethod
    def _transcript(messages: list[MemoryMessage]) -> str:
        return "\n".join(
            (m.content if m.role == "user" else f"（我说）{m.content}") for m in messages
        )

    def _apply_compression(
        self,
        role_id: str,
        old_part: list[MemoryMessage],
        digest: str,
        keep: int,
    ) -> None:
        mem = self.memory_of(role_id)
        recent = mem.messages[-keep:]
        # 摘要为空也允许丢弃（无摘要器时的纯裁剪口径）
        if digest:
            mem.summary = (f"{mem.summary}\n" if mem.summary else "") + digest
        mem.last_summarized_count += len(old_part)
        mem.messages = list(recent)
        mem.pending_chars = sum(m.chars for m in recent)
        mem.compress_count += 1
        return True

    # ----------------------------- 读取 -----------------------------

    def context_messages(self, role_id: str) -> list[dict[str, str]]:
        """角色视角的消息序列（摘要 + 历史）。"""
        mem = self.memory_of(role_id)
        out: list[dict[str, str]] = []
        if mem.summary:
            out.append({"role": "system", "content": f"（此前比赛的记忆摘要）{mem.summary}"})
        out.extend({"role": m.role, "content": m.content} for m in mem.messages)
        return out
