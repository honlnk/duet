"""房间测试工具：选人调用的脚本化替身（F-03 工具提交式）。"""

from __future__ import annotations

import json
from collections.abc import Callable


def fake_pick_factory(
    choice: str = "con-1",
    *,
    calls: list[str] | None = None,
) -> Callable:
    """构造一个可装进 room_mod.pick_llm_for_role 的替身工厂。

    每次选人调用都通过 assign_next 工具提交同一个角色；calls 传入时记录每次提交。
    """

    def factory(session, role_id: str):
        async def call(messages, temperature, max_tokens, thinking, tools):
            if calls is not None:
                calls.append(role_id)
            return {
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": "assign_next",
                            "arguments": json.dumps({"roleId": choice}),
                        }
                    }
                ],
            }

        return call

    return factory


def install_fake_pick(monkeypatch, choice: str = "con-1", *, calls: list[str] | None = None):
    """把选人调用整体替换为脚本替身（room_mod.pick_llm_for_role）。"""
    from duet_langgraph.ws import room as room_mod

    factory = fake_pick_factory(choice, calls=calls)
    monkeypatch.setattr(room_mod, "pick_llm_for_role", factory)
