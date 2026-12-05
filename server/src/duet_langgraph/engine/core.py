"""规则引擎内核（计划 5.x / 8.x，阶段 3）。

纯状态机：输入当前状态与动作，输出新状态与事件；不调用任何模型。
运行层负责「能做到什么」，规则包决定「这场怎样玩」。

不变量（计划 4.3）：
1. 发言只在提交点生效：暂存内容不属于事件，可作废、不占额度、不进事件。
2. 行动权只由引擎流转。
3. 本层不触碰密钥与模型。

发言额度（计划 5.6）：
- 本次允许字数 = floor(剩余秒数 × 每分钟允许字数 ÷ 60)
- 本次实际扣减 = 实际展示字数 ÷ 每分钟允许字数 × 60 × 交锋系数
- 自由辩论第 n 句交锋系数 = max(1 - 0.1×(n-1), 0.5)，换阶段重置
- 池剩余 ≤ 提醒秒数 → 一次提醒事件；允许字数 < 最小有效字数 → 跳过事件
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Literal

from .conditions import ConditionError, evaluate_condition
from .model import (
    FORMAT_VERSION,
    FreeAction,
    RulePackage,
    SequenceAction,
    SpeechParams,
    Stage,
)

GameStatus = Literal["pending", "running", "paused", "ended"]
PauseReason = Literal["user", "error", "viewer_lost", "server_restart"]

CROSS_COEFF_FLOOR = 0.5
CROSS_DECAY = 0.1


class EngineError(Exception):
    """越权操作或状态不允许该操作（可读原因）。"""


# ----------------------------- 事件 -----------------------------

EVENT_TYPES = {
    "game_started",
    "game_paused",
    "game_resumed",
    "game_ended",
    "stage_entered",
    "speech",
    "speech_skipped",
    "quota_reminder",
    "next_assigned",
    "takeover",
    "host_message",
    "verdict_proposed",
    "verdict_confirmed",
    "verdict_rejected",
    "result_declared",
    "error",
}


@dataclass
class GameEvent:
    seq: int
    type: str
    source: str  # 角色 id / "conductor" / "system"
    visibility: str  # public / faction:<id> / role:<id> / private
    payload: dict[str, Any]
    ts: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "type": self.type,
            "source": self.source,
            "visibility": self.visibility,
            "payload": self.payload,
            "ts": self.ts,
        }


# ----------------------------- 文本工具 -----------------------------

SENTENCE_ENDINGS = "。！？；!?;…"


def allowed_chars(seconds_left: float, chars_per_minute: int) -> int:
    """本次允许字数 = floor(剩余秒数 × 语速 ÷ 60)。"""
    if seconds_left <= 0:
        return 0
    return int(seconds_left * chars_per_minute // 60)


def truncate_to_quota(content: str, quota: int) -> str:
    """超限截断：优先在允许字数末尾 10% 范围内最近的句末标点收尾，否则硬截断。"""
    if len(content) <= quota:
        return content
    window_start = max(0, quota - max(1, quota // 10))
    window = content[window_start:quota]
    cut = -1
    for i in range(len(window) - 1, -1, -1):
        if window[i] in SENTENCE_ENDINGS:
            cut = window_start + i + 1
            break
    if cut > 0:
        return content[:cut]
    return content[:quota]


def cross_coefficient(n: int) -> float:
    """自由辩论第 n 句的交锋系数，下限 0.5。"""
    return max(CROSS_COEFF_FLOOR, 1 - CROSS_DECAY * (n - 1))


def speech_cost(chars: int, chars_per_minute: int, coefficient: float = 1.0) -> float:
    """本次实际扣减秒数 = 实际展示字数 ÷ 语速 × 60 × 交锋系数。"""
    if chars_per_minute <= 0:
        return 0.0
    return chars / chars_per_minute * 60 * coefficient


# ----------------------------- 引擎 -----------------------------


@dataclass
class VerdictState:
    winner: str  # 阵营 id 或角色 id
    reason: str
    status: Literal["proposed", "confirmed", "rejected"] = "proposed"
    user_note: str = ""


@dataclass
class EngineSnapshot:
    """引擎完整状态（对局持久化 / 重启恢复用）。"""

    format_version: str = FORMAT_VERSION
    status: GameStatus = "pending"
    pause_reason: PauseReason | None = None
    stage_index: int = -1
    actor_pos: int = 0
    waiting_hosting: bool = False
    host_kind: Literal["opening", "stage_end"] | None = None
    quota: dict[str, float] = field(default_factory=dict)
    completed_actions: int = 0
    cross_n: int = 0
    actor: str | None = None  # 角色 id 或 "conductor"
    next_choice: str | None = None  # 自由辩论：已定（暂存）的下一位
    control: dict[str, str] = field(default_factory=dict)  # role_id -> ai | user
    verdict: VerdictState | None = None
    ended_reason: str | None = None
    winner: str | None = None
    events: list[GameEvent] = field(default_factory=list)
    # 待选状态（F-04）：发言已提交、行动权未流转，等待上一位发言者（或规则）指定下一位
    pending_pick: bool = False
    pending_pick_by: str | None = None
    # 已发出的低额提醒键（F-08：pool|role，每角色每额度池只提醒一次）
    reminded: list[str] = field(default_factory=list)


class GameEngine:
    """一场对局的规则引擎。一个实例 = 一场对局。"""

    def __init__(self, rules: RulePackage) -> None:
        self.rules = rules
        self.status: GameStatus = "pending"
        self.pause_reason: PauseReason | None = None
        self.stage_index = -1
        self.actor_pos = 0
        self.waiting_hosting = False
        self.host_kind: Literal["opening", "stage_end"] | None = None
        # 额度池：key = 角色 id（person）或阵营 id（team）；值 = 剩余秒数
        self.quota: dict[str, float] = {}
        self.completed_actions = 0
        self.cross_n = 0
        self.actor: str | None = None
        self.next_choice: str | None = None
        self.control: dict[str, str] = {}
        self.verdict: VerdictState | None = None
        self.ended_reason: str | None = None
        self.winner: str | None = None
        # 待选状态（F-04）与已提醒集合（F-08）
        self.pending_pick = False
        self.pending_pick_by: str | None = None
        self.reminded: set[str] = set()
        self._events: list[GameEvent] = []
        self._seq = 0

    # ----------------------------- 基础 -----------------------------

    def _emit(self, type_: str, source: str, visibility: str, payload: dict[str, Any]) -> GameEvent:
        self._seq += 1
        event = GameEvent(
            seq=self._seq,
            type=type_,
            source=source,
            visibility=visibility,
            payload=payload,
            ts=int(time.time() * 1000),
        )
        self._events.append(event)
        return event

    @property
    def events(self) -> list[GameEvent]:
        return list(self._events)

    def events_visible_to(self, viewer: str) -> list[GameEvent]:
        """按可见范围过滤事件流。viewer = 角色 id、'conductor' 或 'audience'。"""
        out = []
        role = next((r for r in self.rules.roles if r.id == viewer), None)
        for e in self._events:
            vis = e.visibility
            if vis == "public":
                out.append(e)
            elif vis.startswith("faction:") and role is not None:
                if vis.split(":", 1)[1] == role.faction:
                    out.append(e)
            elif vis.startswith("role:") and vis.split(":", 1)[1] == viewer:
                out.append(e)
            elif vis == "private" and viewer == "conductor":
                out.append(e)
        return out

    def stage(self) -> Stage | None:
        if 0 <= self.stage_index < len(self.rules.stages):
            return self.rules.stages[self.stage_index]
        return None

    def stage_action(self) -> SequenceAction | FreeAction | None:
        """当前阶段的行动定义（conductor 阶段返回 None）。"""
        st = self.stage()
        if st is None or st.action.kind == "conductor":
            return None
        return st.action

    def stage_speech(self) -> SpeechParams:
        """当前阶段生效的发言参数（阶段覆盖默认值）。"""
        defaults = self.rules.speech_defaults
        st = self.stage()
        sp = getattr(st.action, "speech", None) if st is not None else None
        return SpeechParams(
            quota_owner=sp.quota_owner if sp else defaults.quota_owner,
            seconds=sp.seconds if sp else defaults.seconds,
            chars_per_minute=sp.chars_per_minute if sp else defaults.chars_per_minute,
            cross_coefficient=sp.cross_coefficient if sp else False,
        )

    def controller_of(self, role_id: str) -> str:
        """角色当前由谁控制：'user' 或 'ai'。"""
        return self.control.get(role_id, "ai")

    def role(self, role_id: str):
        return next((r for r in self.rules.roles if r.id == role_id), None)

    # ----------------------------- 生命周期 -----------------------------

    def start(self) -> list[GameEvent]:
        if self.status != "pending":
            raise EngineError(f"只有待开始的对局能开始（当前 {self.status}）")
        self.status = "running"
        self._init_quotas()
        started = self._emit("game_started", "system", "public", {"game": self.rules.game.id})
        # 开场比赛同理：先触发一次开场主持回合，再进入第一阶段（计划 5.3.4）
        self.waiting_hosting = True
        self.host_kind = "opening"
        return [started]

    def _init_quotas(self) -> None:
        self.quota = {}
        for st in self.rules.stages:
            sp = getattr(st.action, "speech", None)
            if sp is None:
                continue
            if sp.quota_owner == "person":
                for actor in self._stage_actors(st):
                    self.quota.setdefault(actor, sp.seconds)
            else:
                for faction in {r.faction for r in self.rules.roles}:
                    self.quota.setdefault(f"team:{faction}", sp.seconds)

    def _stage_actors(self, st: Stage) -> list[str]:
        if isinstance(st.action, SequenceAction):
            return list(dict.fromkeys(st.action.actors))
        if isinstance(st.action, FreeAction):
            return [r.id for r in self.rules.roles]
        return []

    def pause(self, reason: PauseReason = "user") -> GameEvent:
        if self.status != "running":
            raise EngineError(f"只有进行中的对局能暂停（当前 {self.status}）")
        self.status = "paused"
        self.pause_reason = reason
        return self._emit("game_paused", "system", "public", {"reason": reason})

    def resume(self) -> GameEvent:
        if self.status != "paused":
            raise EngineError(f"只有暂停的对局能继续（当前 {self.status}）")
        self.status = "running"
        reason = self.pause_reason
        self.pause_reason = None
        return self._emit("game_resumed", "system", "public", {"from": reason})

    def end(self, reason: str) -> GameEvent:
        """用户要求提前结束（进行中/暂停/待开始均可）。"""
        if self.status == "ended":
            raise EngineError("对局已结束")
        self.status = "ended"
        self.ended_reason = reason
        # 对局结束即不存在「下一位」，待选状态一并清除（F-04）
        self.pending_pick = False
        self.pending_pick_by = None
        return self._emit("game_ended", "system", "public", {"reason": reason})

    # ----------------------------- 主持回合 -----------------------------

    def current_actor(self) -> str | None:
        """当前行动者：角色 id 或 'conductor'；等待主持时为 None。"""
        if self.status != "running" or self.waiting_hosting:
            return None
        return self.actor

    def controller_of_actor(self) -> str:
        """当前行动者的控制者：'user' / 'ai' / 'conductor'。"""
        if self.actor == "conductor":
            return "conductor"
        if self.actor is None:
            return "system"
        return self.controller_of(self.actor)

    def host_complete(
        self, announcement: str | None, *, error: str | None = None
    ) -> list[GameEvent]:
        """完成一次主持回合：发表主持发言（可空=模板兜底）并切换到下一阶段。

        - 开场主持 → 进入第一阶段；
        - 阶段完成主持 → 进入下一阶段；
        - announcement 为 None 表示主持失败走模板公告（error 记入事件）。
        主持发言是正式事件：公开进入事件流（计划 5.3 / 6.2）。
        """
        if not self.waiting_hosting:
            raise EngineError("当前不在等待主持")
        if self.status != "running":
            raise EngineError(f"对局不在进行中（当前 {self.status}）")
        events: list[GameEvent] = []
        kind = self.host_kind or "stage_end"
        next_index = 0 if kind == "opening" else self.stage_index + 1
        if next_index >= len(self.rules.stages):
            raise EngineError("没有更多阶段可以切换")
        prompt = (self.rules.stages[next_index].host_prompt or "") if kind == "stage_end" else ""
        text = announcement
        if text is None:
            # 主持失败兜底：模板公告（计划 5.3.5）
            st = self.rules.stages[next_index]
            text = prompt or f"进入下一阶段：{st.name}。"
            events.append(
                self._emit(
                    "error",
                    "conductor",
                    "public",
                    {"where": "hosting", "detail": error or "主持回合失败，使用模板公告"},
                )
            )
        events.append(
            self._emit("host_message", "conductor", "public", {"text": text, "kind": kind})
        )
        self._enter_stage(next_index, events)
        self.waiting_hosting = False
        self.host_kind = None
        return events

    def host_speech(self, text: str, *, directed_to: str | None = None) -> GameEvent:
        """主持发言（阶段 10，不切换阶段）。

        - directed_to 为空：公开，进入全体角色记忆；
        - directed_to 指定角色：只进该角色记忆（visibility=role:x）。
        """
        if self.status not in ("running", "paused"):
            raise EngineError(f"对局不在进行中或暂停中（当前 {self.status}）")
        content = text.strip()
        if not content:
            raise EngineError("主持发言不能为空")
        visibility = "public"
        if directed_to:
            role = self.role(directed_to)
            if role is None:
                raise EngineError(f"角色不存在：{directed_to}")
            visibility = f"role:{role.id}"
        return self._emit(
            "host_message",
            "conductor",
            visibility,
            {"text": content, "kind": "ad_hoc", "directed": bool(directed_to)},
        )

    def _enter_stage(
        self,
        index: int,
        events: list[GameEvent],
        *,
        switch_reason: str = "",
        skipped: list[str] | None = None,
    ) -> None:
        self.stage_index = index
        self.completed_actions = 0
        self.cross_n = 0
        self.next_choice = None
        self.pending_pick = False
        self.pending_pick_by = None
        st = self.rules.stages[index]
        payload: dict[str, Any] = {"stage": st.id, "name": st.name, "index": index}
        if switch_reason:
            payload["reason"] = switch_reason
        if skipped:
            payload["skippedStages"] = skipped
        events.append(self._emit("stage_entered", "system", "public", payload))
        # 确定首位行动者
        if isinstance(st.action, SequenceAction):
            self.actor_pos = 0
            self.actor = st.action.actors[0] if st.action.actors else None
        elif isinstance(st.action, FreeAction):
            self.actor = st.action.first
        else:
            self.actor = "conductor"
            return
        if self.actor is not None:
            self.check_low_quota_reminder(self.actor, events)

    # ----------------------------- 额度 -----------------------------

    def _pool_key(self, role_id: str, sp: SpeechParams) -> str:
        if sp.quota_owner == "team":
            role = self.role(role_id)
            return f"team:{role.faction}" if role else f"team:{role_id}"
        return role_id

    def quota_left(self, role_id: str) -> float:
        """角色可用的剩余秒数（队伍共享时取所属队伍池）。"""
        sp = self.stage_speech()
        key = self._pool_key(role_id, sp)
        return self.quota.get(key, 0.0)

    def allowed_chars_for(self, role_id: str) -> int:
        sp = self.stage_speech()
        return allowed_chars(self.quota_left(role_id), sp.chars_per_minute)

    def check_low_quota_reminder(self, role_id: str, events: list[GameEvent]) -> None:
        """低额提醒统一入口（F-08）：每个角色在每个额度池里只提醒一次。

        两处发起点（行动权流转到该角色 / 该角色发言后池子跌破提醒线）都走这里；
        事件去重靠 reminded 键（随快照持久化，重启后不会重复提醒）。
        """
        sp = self.stage_speech()
        pool = self._pool_key(role_id, sp)
        left = self.quota.get(pool, 0.0)
        threshold = self.rules.speech_defaults.low_quota_remind_sec
        if not (0 < left <= threshold):
            return
        key = f"{pool}|{role_id}"
        if key in self.reminded:
            return
        self.reminded.add(key)
        events.append(
            self._emit(
                "quota_reminder",
                "system",
                "public",
                {"role": role_id, "leftSec": round(left, 2)},
            )
        )

    # ----------------------------- 指挥家干预（F-19） -----------------------------

    def skip_action(self, reason: str = "") -> list[GameEvent]:
        """跳过当前行动（F-19）：不扣额度、不算发言，行动权照常流转并评估阶段完成。

        裁决阶段（指挥家当值）不能跳过。
        """
        if self.status != "running":
            raise EngineError(f"对局不在进行中（当前 {self.status}）")
        if self.waiting_hosting:
            raise EngineError("正在等待主持回合，没有可跳过的行动")
        if self.actor is None or self.actor == "conductor":
            raise EngineError("裁决阶段不能跳过，可以结束对局")
        events: list[GameEvent] = []
        events.append(
            self._emit(
                "speech_skipped",
                self.actor,
                self._stage_visibility(),
                {"reason": "conductor_skip", "detail": reason},
            )
        )
        self.completed_actions += 1
        if isinstance(self.stage_action(), FreeAction):
            self._advance_free(None, events)
        else:
            self._advance_sequence(events)
        self._evaluate_completion(events)
        return events

    def force_switch_stage(
        self, target_index: int | None = None, reason: str = ""
    ) -> list[GameEvent]:
        """强制切换阶段（F-19）：提前进入下一阶段，或跳到后面的某个阶段；不能回退。

        中间被跳过的阶段记入「进入阶段」事件的载荷（复用事件类型，不新增）。
        """
        if self.status != "running":
            raise EngineError(f"对局不在进行中（当前 {self.status}）")
        if target_index is None:
            target_index = self.stage_index + 1
        if target_index <= self.stage_index:
            raise EngineError("不能回退到已进行过的阶段")
        if target_index >= len(self.rules.stages):
            raise EngineError("没有更多阶段可以切换")
        skipped = [self.rules.stages[i].id for i in range(self.stage_index + 1, target_index)]
        label = "跳过阶段" if skipped else "提前切换"
        detail = f"{label}：{reason}" if reason else label
        events: list[GameEvent] = []
        if self.waiting_hosting:
            # 强制切换绕过主持过渡
            self.waiting_hosting = False
            self.host_kind = None
        self._enter_stage(target_index, events, switch_reason=detail, skipped=skipped)
        return events

    # ----------------------------- 行动权：自由辩论候选 -----------------------------

    def candidate_sets(self) -> list[list[str]]:
        """自由辩论的有序候选集合（计划 5.5）：取第一个非空集合。"""
        st = self.stage()
        assert isinstance(st.action, FreeAction)
        actor_role = self.role(self.actor or "")
        if actor_role is None:
            return []
        my_faction = actor_role.faction
        sets: list[list[str]] = []
        for cs in st.action.candidates:
            members = []
            for r in self.rules.roles:
                is_opponent = r.faction != my_faction
                if cs.faction == "opponent" and not is_opponent:
                    continue
                if cs.faction == "own" and r.faction != my_faction:
                    continue
                # 允许指定刚刚发言过的对手（不排除任何人）
                if self._faction_quota_left(r.faction, st.action) > cs.min_quota_sec:
                    members.append(r.id)
            sets.append(members)
            if members:
                return [members]
        return []

    def _faction_quota_left(self, faction: str, action: FreeAction) -> float:
        return self.quota.get(f"team:{faction}", 0.0)

    def legal_candidates(self) -> list[str]:
        """当前行动者可指定的全部合法候选（第一个非空集合）。"""
        if not isinstance(self.stage_action(), FreeAction):
            return []
        sets = self.candidate_sets()
        return sets[0] if sets else []

    def has_legal_action(self) -> bool:
        """本阶段是否还有合法行动：存在候选人且其额度允许最小有效字数。"""
        if self.actor == "conductor" or self.actor is None:
            return False
        sp = self.stage_speech()
        min_chars = self.rules.speech_defaults.min_effective_chars
        need_sec = min_chars / sp.chars_per_minute * 60
        if self.quota_left(self.actor) >= need_sec:
            return True
        for cand in self.legal_candidates():
            if self.quota_left(cand) >= need_sec:
                return True
        return False

    def auto_assign_next(self) -> str | None:
        """规则代选（计划 5.5）：剩余时间最多 → 本场发言次数最少 → 辩手次序。"""
        candidates = self.legal_candidates()
        if not candidates:
            return None

        def sort_key(role_id: str) -> tuple[float, int, int]:
            faction_left = self.quota_left(role_id)
            speak_count = sum(1 for e in self._events if e.type == "speech" and e.source == role_id)
            order = next((i for i, r in enumerate(self.rules.roles) if r.id == role_id), 999)
            return (-faction_left, speak_count, order)

        chosen = sorted(candidates, key=sort_key)[0]
        self.next_choice = chosen
        return chosen

    def set_next_choice(self, role_id: str) -> GameEvent:
        """当前辩手指定下一位（暂存选择，提交时校验；不消耗额度）。"""
        if self.status != "running":
            raise EngineError("对局不在进行中")
        if not isinstance(self.stage_action(), FreeAction):
            raise EngineError("当前阶段不是自由辩论，不能指定下一位")
        if role_id not in self.legal_candidates():
            raise EngineError(f"「{role_id}」不是合法候选")
        self.next_choice = role_id
        return self._emit(
            "next_assigned", self.actor or "system", "public", {"next": role_id, "by": "actor"}
        )

    # ----------------------------- 待选（F-04） -----------------------------

    def legal_candidates_from(self, perspective_role_id: str | None) -> list[str]:
        """以指定角色视角计算合法候选（待选期间按上一位发言者视角）。"""
        if not isinstance(self.stage_action(), FreeAction):
            return []
        saved = self.actor
        if perspective_role_id is not None:
            self.actor = perspective_role_id
        try:
            return self.legal_candidates()
        finally:
            self.actor = saved

    def resolve_pending_choice(self, role_id: str | None) -> list[GameEvent]:
        """处理待选（F-04）：传角色则校验后流转（辩手指定）；传空则规则代选。

        两者都产生 next_assigned 事件；非法角色报错（事件流不变，仍在待选）。
        待选期间合法候选按上一位发言者的视角计算。
        """
        if not self.pending_pick:
            raise EngineError("当前不在等待指定下一位")
        if self.status == "ended":
            raise EngineError("对局已结束")
        speaker = self.pending_pick_by or self.actor
        candidates = self.legal_candidates_from(speaker)
        if role_id is not None and role_id not in candidates:
            raise EngineError(f"「{role_id}」不能指定：不在合法候选中")
        events: list[GameEvent] = []
        self.pending_pick = False
        self.pending_pick_by = None
        if role_id is not None:
            chosen, by = role_id, "actor"
            source = speaker or "system"
        else:
            chosen = self.auto_assign_next()  # 会写入 next_choice，转正后清掉
            self.next_choice = None
            by = "rule"
            source = "system"
            if chosen is None:
                self.actor = None
                return events
        self.actor = chosen
        events.append(self._emit("next_assigned", source, "public", {"next": chosen, "by": by}))
        self.check_low_quota_reminder(chosen, events)
        return events

    # ----------------------------- 发言提交 -----------------------------

    def submit_speech(
        self,
        content: str,
        *,
        next_choice: str | None = None,
        display_chars: int | None = None,
        defer_free_advance: bool = False,
    ) -> list[GameEvent]:
        """提交一条发言（提交点：计划 5.2.4）。

        - content 为原始发言文本；引擎按允许字数截断（超限处理）。
        - display_chars 供上层按实际展示字数提交（断线续播时不重复扣额度）。
        - next_choice 仅自由辩论有效；非法或缺席时按规则代选（Q-2 / 5.5）。
        - defer_free_advance（F-04）：用户在自由行动阶段提交且没有现成选择时，
          发言照常提交（事件、扣额、记忆不变），但行动权不流转——引擎进入
          「待选」状态，由上一位发言者指定下一位，或计时到期规则代选。
          这句发言恰好让阶段完成时不进入待选（直接等待主持）。
        返回本句产生的事件列表（发言事件、跳过事件、提醒事件、阶段切换由主持回合完成）。
        """
        if self.status != "running":
            raise EngineError(f"对局不在进行中（当前 {self.status}）")
        if self.waiting_hosting:
            raise EngineError("正在等待主持回合，不能提交发言")
        if self.pending_pick:
            raise EngineError("正在等待指定下一位，不能提交发言")
        if self.actor is None or self.actor == "conductor":
            raise EngineError("当前行动者不是角色")
        speaker = self.actor
        sp = self.stage_speech()
        events: list[GameEvent] = []
        is_free = isinstance(self.stage_action(), FreeAction)

        quota = self.allowed_chars_for(speaker)
        min_chars = self.rules.speech_defaults.min_effective_chars
        if quota < min_chars:
            # 允许字数不足最小有效字数：跳过这一句，不消耗额度（计划 5.6）
            events.append(
                self._emit(
                    "speech_skipped",
                    speaker,
                    self._stage_visibility(),
                    {"reason": "quota_below_min", "quota": quota},
                )
            )
        else:
            shown = truncate_to_quota(content, quota)
            chars = len(shown) if display_chars is None else min(display_chars, quota)
            coeff = cross_coefficient(self.cross_n + 1) if sp.cross_coefficient else 1.0
            cost = speech_cost(chars, sp.chars_per_minute, coeff)
            pool = self._pool_key(speaker, sp)
            self.quota[pool] = max(0.0, self.quota.get(pool, 0.0) - cost)
            if sp.cross_coefficient:
                self.cross_n += 1
            events.append(
                self._emit(
                    "speech",
                    speaker,
                    self._stage_visibility(),
                    {
                        "text": shown,
                        "roleName": self.role(speaker).name if self.role(speaker) else speaker,
                        "chars": chars,
                        "truncated": len(shown) < len(content)
                        or (display_chars or 0) < len(content),
                        "costSec": round(cost, 2),
                        "coeff": round(coeff, 3) if sp.cross_coefficient else 1.0,
                        "poolLeftSec": round(self.quota.get(pool, 0.0), 2),
                        "controller": self.controller_of(speaker),
                    },
                )
            )
            # 低额提醒（F-08）：与流转时共用同一入口，去重
            self.check_low_quota_reminder(speaker, events)

        self.completed_actions += 1

        # 行动权流转
        if is_free:
            if defer_free_advance and not (next_choice or self.next_choice):
                # 先评估阶段完成：这句说完阶段就完成时，不进入待选（F-04 #9）
                self._evaluate_completion(events)
                if not self.waiting_hosting:
                    self.pending_pick = True
                    self.pending_pick_by = speaker
                return events
            self._advance_free(next_choice, events)
        else:
            self._advance_sequence(events)

        # 阶段完成评估（计划 5.3.1）
        self._evaluate_completion(events)
        return events

    def _stage_visibility(self) -> str:
        st = self.stage()
        if st is None:
            return "public"
        vis = st.action.visibility
        if vis == "public":
            return "public"
        if vis == "faction":
            role = self.role(self.actor or "")
            return f"faction:{role.faction}" if role else "public"
        if vis == "role":
            return f"role:{self.actor}"
        return "private"

    def _advance_sequence(self, events: list[GameEvent]) -> None:
        st = self.stage()
        assert isinstance(st.action, SequenceAction)
        # 固定顺序：按出现次序推进（重复角色按序行动）
        self.actor_pos += 1
        nxt = st.action.actors[self.actor_pos] if self.actor_pos < len(st.action.actors) else None
        self.actor = nxt
        if nxt is not None:
            self.check_low_quota_reminder(nxt, events)

    def _advance_free(self, next_choice: str | None, events: list[GameEvent]) -> None:
        choice = next_choice or self.next_choice
        self.next_choice = None
        candidates = self.legal_candidates()
        if choice and choice in candidates:
            chosen = choice
            by = "actor"
        else:
            # 暂存的选择在提交时重新校验；校验不通过按代选处理（计划 5.5）
            chosen = self.auto_assign_next()
            by = "rule"
            if chosen is None:
                self.actor = None
                return
        self.actor = chosen
        events.append(self._emit("next_assigned", "system", "public", {"next": chosen, "by": by}))
        self.check_low_quota_reminder(chosen, events)

    # ----------------------------- 阶段完成 -----------------------------

    def note_error(self, where: str, detail: str) -> GameEvent:
        """非引擎故障的运行期错误（如合成失败）写入公开事件流（计划 7.5）。"""
        return self._emit("error", "system", "public", {"where": where, "detail": detail})

    def _facts(self) -> dict[str, Any]:
        return {
            "gameStatus": self.status,
            "stageId": self.stage().id if self.stage() else None,
            "completedActions": self.completed_actions,
            "hasLegalAction": self.has_legal_action(),
            "factionsWithQuota": sum(
                1
                for f in {r.faction for r in self.rules.roles}
                if self.quota.get(f"team:{f}", 0.0) > 0
            ),
            "candidateFactionQuota": self.quota_left(self.actor) if self.actor else 0.0,
            "verdictConfirmed": bool(self.verdict and self.verdict.status == "confirmed"),
            "fixedSequenceCount": len(getattr(self.stage_action(), "actors", []) or []),
        }

    def _evaluate_completion(self, events: list[GameEvent]) -> None:
        st = self.stage()
        if st is None or self.status != "running":
            return
        if st.completion is not None:
            try:
                done = evaluate_condition(st.completion, self._facts())
            except ConditionError as e:
                events.append(
                    self._emit(
                        "error", "system", "public", {"where": "completion", "detail": str(e)}
                    )
                )
                done = False
        elif isinstance(st.action, SequenceAction):
            done = self.completed_actions >= len(st.action.actors)
        else:
            done = not self.has_legal_action()
        if done:
            # 进入「等待主持」（计划 5.3.2）；verdict 阶段之前的最后一个发言阶段照常
            self.waiting_hosting = True
            self.host_kind = "stage_end"
            self.actor = None

    # ----------------------------- 裁决 -----------------------------

    def propose_verdict(self, winner: str, reason: str) -> GameEvent:
        """指挥家提出裁决（胜方与理由），生成待确认（计划 5.4 / F-19）。

        裁决失败暂停后（status=paused 且停在裁决阶段）也允许再次提出。
        """
        stage = self.stage()
        in_verdict = stage is not None and stage.action.kind == "conductor"
        if not in_verdict or self.actor != "conductor":
            raise EngineError("当前不在裁决阶段，不能提出裁决")
        if self.status == "ended":
            raise EngineError(f"对局已结束（当前 {self.status}）")
        faction_ids = {f.id for f in self.rules.factions}
        if winner not in faction_ids and self.role(winner) is None:
            raise EngineError(f"胜方「{winner}」既不是阵营也不是角色")
        self.verdict = VerdictState(winner=winner, reason=reason, status="proposed")
        return self._emit(
            "verdict_proposed",
            "conductor",
            "public",
            {"winner": winner, "reason": reason},
        )

    def resolve_verdict(self, approved: bool, user_note: str = "") -> list[GameEvent]:
        """用户回应待确认：同意 → 记录同意；不同意（可带意见）→ 重新裁决。"""
        if not self.verdict or self.verdict.status != "proposed":
            raise EngineError("没有待确认的裁决")
        events: list[GameEvent] = []
        if approved:
            self.verdict.status = "confirmed"
            events.append(
                self._emit(
                    "verdict_confirmed",
                    "system",
                    "public",
                    {"winner": self.verdict.winner},
                )
            )
        else:
            self.verdict.status = "rejected"
            self.verdict.user_note = user_note
            events.append(
                self._emit(
                    "verdict_rejected",
                    "system",
                    "public",
                    {"winner": self.verdict.winner, "note": user_note},
                )
            )
            # 回到指挥家重新裁决（行动权仍在 conductor）
        return events

    def declare_result(self, announcement: str) -> list[GameEvent]:
        """主持宣布结果：必须有用户的同意记录，否则拒绝（验收 8）。"""
        if not self.verdict or self.verdict.status != "confirmed":
            raise EngineError("没有经用户同意的裁决，不能宣布结果")
        if self.status != "running":
            raise EngineError(f"对局不在进行中（当前 {self.status}）")
        events = [
            self._emit(
                "host_message",
                "conductor",
                "public",
                {"text": announcement, "kind": "verdict"},
            )
        ]
        self.winner = self.verdict.winner
        self.status = "ended"
        self.ended_reason = "verdict_declared"
        events.append(
            self._emit(
                "game_ended",
                "system",
                "public",
                {"reason": "verdict_declared", "winner": self.winner},
            )
        )
        return events

    # ----------------------------- 接管（计划 5.7） -----------------------------

    def take_over(self, role_id: str) -> list[GameEvent]:
        """用户接管一个角色：同一时刻只接管一个，接管另一个时原角色自动交还。"""
        if not self.rules.takeover.enabled:
            raise EngineError("本玩法不支持接管")
        role = self.role(role_id)
        if role is None:
            raise EngineError(f"角色「{role_id}」不存在")
        if self.status == "ended":
            raise EngineError("对局已结束，不能接管")
        if self.controller_of(role_id) == "user":
            return []
        # 自动交还原被接管角色
        events: list[GameEvent] = []
        previous = next((rid for rid, c in self.control.items() if c == "user"), None)
        if previous is not None:
            self.control[previous] = "ai"
            events.append(
                self._emit("takeover", "system", "public", {"role": previous, "controller": "ai"})
            )
        self.control[role_id] = "user"
        events.append(
            self._emit("takeover", "system", "public", {"role": role_id, "controller": "user"})
        )
        return events

    def release(self, role_id: str) -> list[GameEvent]:
        """交还角色给 AI。"""
        if self.controller_of(role_id) != "user":
            raise EngineError(f"角色「{role_id}」不由用户控制")
        self.control[role_id] = "ai"
        event = self._emit("takeover", "system", "public", {"role": role_id, "controller": "ai"})
        return [event]

    # ----------------------------- 快照 -----------------------------

    def snapshot(self) -> EngineSnapshot:
        return EngineSnapshot(
            status=self.status,
            pause_reason=self.pause_reason,
            stage_index=self.stage_index,
            actor_pos=self.actor_pos,
            waiting_hosting=self.waiting_hosting,
            host_kind=self.host_kind,
            quota=dict(self.quota),
            completed_actions=self.completed_actions,
            cross_n=self.cross_n,
            actor=self.actor,
            next_choice=self.next_choice,
            control=dict(self.control),
            verdict=dict(
                winner=self.verdict.winner,
                reason=self.verdict.reason,
                status=self.verdict.status,
                user_note=self.verdict.user_note,
            )
            if self.verdict
            else None,
            ended_reason=self.ended_reason,
            winner=self.winner,
            events=list(self._events),
            pending_pick=self.pending_pick,
            pending_pick_by=self.pending_pick_by,
            reminded=sorted(self.reminded),
        )

    def restore(self, snap: EngineSnapshot, *, mark_interrupted: bool = False) -> None:
        """从快照恢复。mark_interrupted=True 时按「服务中断」转暂停（计划 5.8）。"""
        self.status = snap.status
        self.pause_reason = snap.pause_reason
        self.stage_index = snap.stage_index
        self.actor_pos = snap.actor_pos
        self.waiting_hosting = snap.waiting_hosting
        self.host_kind = snap.host_kind
        self.quota = dict(snap.quota)
        self.completed_actions = snap.completed_actions
        self.cross_n = snap.cross_n
        self.actor = snap.actor
        self.next_choice = snap.next_choice
        self.control = dict(snap.control)
        self.verdict = (
            VerdictState(
                winner=snap.verdict["winner"],
                reason=snap.verdict["reason"],
                status=snap.verdict["status"],
                user_note=snap.verdict["user_note"],
            )
            if snap.verdict
            else None
        )
        self.ended_reason = snap.ended_reason
        self.winner = snap.winner
        self.pending_pick = bool(snap.pending_pick)
        self.pending_pick_by = snap.pending_pick_by
        self.reminded = set(snap.reminded)
        self._events = list(snap.events)
        self._seq = self._events[-1].seq if self._events else 0
        if mark_interrupted and self.status == "running":
            # 服务重启后进行中的对局变为暂停，原因「服务中断」（计划 5.8）
            self.status = "paused"
            self.pause_reason = "server_restart"
            self._emit("game_paused", "system", "public", {"reason": "server_restart"})

    # ----------------------------- 统计（结算） -----------------------------

    def statistics(self) -> dict[str, Any]:
        """发言统计（计划 5.4）：每人次数、字数、用时；双方合计。引擎数据，直接展示。"""
        per_role: dict[str, dict[str, Any]] = {
            r.id: {"name": r.name, "count": 0, "chars": 0, "seconds": 0.0} for r in self.rules.roles
        }
        for e in self._events:
            if e.type != "speech":
                continue
            entry = per_role.get(e.source)
            if entry is None:
                continue
            entry["count"] += 1
            entry["chars"] += int(e.payload.get("chars", 0))
            entry["seconds"] += float(e.payload.get("costSec", 0.0))
        by_faction: dict[str, dict[str, Any]] = {}
        for r in self.rules.roles:
            agg = by_faction.setdefault(r.faction, {"count": 0, "chars": 0, "seconds": 0.0})
            entry = per_role[r.id]
            agg["count"] += entry["count"]
            agg["chars"] += entry["chars"]
            agg["seconds"] += round(entry["seconds"], 2)
        return {
            "roles": per_role,
            "factions": by_faction,
            "winner": self.winner,
            "verdictReason": self.verdict.reason if self.verdict else None,
        }
