"""契约模型层（v3 清场后仅保留服务连接相关与公共工具）。

所有对外字段的序列化名恒为 camelCase（与前端契约逐字段对齐）：
- 入参解析：populate_by_name（camelCase 与 snake_case 都可接受）
- 出参序列化：model_dump(by_alias=True)
"""

from __future__ import annotations

import random
import string
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

ApiProtocol = Literal["openai", "openai-responses", "anthropic", "gemini"]


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


def dump_model(model: BaseModel, *, nullable: frozenset[str] = frozenset()) -> dict[str, Any]:
    """序列化：None 键省略；nullable 集合内的字段 None 时保留为 null。"""
    data = model.model_dump(by_alias=True, exclude_none=True)
    for name in nullable:
        if name not in type(model).model_fields:
            continue
        alias = to_camel(name)
        if getattr(model, name) is None and alias not in data:
            data[alias] = None
    return data


def gen_id() -> str:
    """与 TS genId 同构：8 位随机 base36 + 时间戳 base36 尾 4 位。"""
    alphabet = string.digits + string.ascii_lowercase
    rand = "".join(random.choices(alphabet, k=8))
    ts = ""
    n = int(time.time() * 1000)
    digits = []
    while n:
        digits.append(alphabet[n % 36])
        n //= 36
    ts = "".join(reversed(digits))[-4:]
    return rand + ts


def now_ms() -> int:
    return int(time.time() * 1000)


# ============================== Provider ==============================


class ProviderPricing(CamelModel):
    currency: str = "CNY"
    input_per_m_tok: float
    output_per_m_tok: float
    cache_hit_enabled: bool = True
    cache_hit_per_m_tok: float
    cache_write_enabled: bool = False
    cache_write_per_m_tok: float = 0


class Provider(CamelModel):
    id: str
    name: str
    base_url: str
    api_key: str
    model: str
    protocol: ApiProtocol = "openai"
    pricing: ProviderPricing
    thinking_config: dict[str, Any] | None = None


class ProviderListItem(CamelModel):
    id: str
    name: str
    base_url: str
    model: str
    protocol: ApiProtocol
    pricing: ProviderPricing
    thinking_config: dict[str, Any] | None = None
    api_key_masked: str


class ProviderFormData(CamelModel):
    name: str
    base_url: str
    api_key: str
    model: str
    protocol: ApiProtocol | None = None
    pricing: dict[str, Any] | None = None
    thinking_config: dict[str, Any] | None = None


# ============================== usage（归一化） ==============================


class NormalizedUsage(CamelModel):
    """对齐 TS NormalizedUsage（snake_case 字段名，非 camel）。"""

    model_config = ConfigDict(populate_by_name=True)

    prompt_tokens: int = 0
    completion_tokens: int = 0
    prompt_cache_hit_tokens: int = 0
    prompt_cache_miss_tokens: int = 0
    prompt_cache_write_tokens: int = 0
