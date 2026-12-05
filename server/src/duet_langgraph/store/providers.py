"""providers.json 存储层（四类服务连接）。

单进程内存权威 + 变更即落盘（tmp+rename 原子写）。

阶段 1 扩展（最小扩展，格式向后兼容）：
- 每条连接增加 ``category``：``text`` / ``tts`` / ``asr`` / ``image``；
  旧文件没有该字段，一律按 ``text``（文字模型）读取。
- 顶层增加 ``defaults``：四个类别各自的默认连接 id；
  旧文件的 ``defaultId`` 读作 ``defaults.text``。
- 旧文件不做主动改写：只有发生增删改/设默认等保存动作时，才写入新结构，
  且原有连接与密钥原样保留。
- 旧接口 ``/api/providers`` 仅暴露文字模型，返回结构与原来逐字段一致；
  四类连接的完整读写走 ``/api/service-connections``。
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from typing import Any

from ..config import get_config
from ..schemas import (
    Provider,
    ProviderFormData,
    ProviderPricing,
)
from ..utils.cost import FALLBACK_INPUT_PER_MTOK, FALLBACK_OUTPUT_PER_MTOK

logger = logging.getLogger(__name__)

CATEGORIES: tuple[str, ...] = ("text", "tts", "asr", "image")

# 文字模型默认参数（计划 9.1）
DEFAULT_CONTEXT_WINDOW = 256_000
DEFAULT_COMPRESSION_RATIO = 0.8

# 语音/生图默认参数（计划 9.1、附录 A）
DEFAULT_TTS_GENERATION = "3.0"
DEFAULT_TTS_MODEL = "doubao-seed-tts-3.0"
DEFAULT_TTS_RESOURCE_ID = "seed-tts-2.0"
DEFAULT_TTS_BASE_URL_3 = "https://voice.cn-beijing.volces.com"
DEFAULT_TTS_BASE_URL_2 = "https://openspeech.bytedance.com"
DEFAULT_ASR_RESOURCE_ID = "volc.seedasr.sauc.duration"
DEFAULT_ASR_ENDPOINT_VARIANT = "bigmodel_async"
DEFAULT_ASR_BASE_URL = "wss://openspeech.bytedance.com"
DEFAULT_IMAGE_BASE_URL = "https://ark.cn-beijing.volces.com"
DEFAULT_IMAGE_MODEL = "doubao-seedream-5-5-261028"

TTS_GENERATIONS = ("3.0", "2.0")
ASR_ENDPOINT_VARIANTS = ("bigmodel_async", "bigmodel", "bigmodel_nostream")
AUTH_MODES = ("apiKey", "appAccess")


def _round4(n: float) -> float:
    return round(n * 10000) / 10000


def normalize_pricing(p: dict[str, Any] | None) -> ProviderPricing:
    """归一化价格配置：补全缺失字段（与 TS normalizePricing 同规则）。"""
    p = p or {}

    def num(key: str, default: float) -> float:
        v = p.get(key)
        try:
            n = float(v) if v is not None else None
        except (TypeError, ValueError):
            n = None
        return n if n is not None and n >= 0 else default

    input_per_m_tok = num("inputPerMTok", FALLBACK_INPUT_PER_MTOK)
    output_per_m_tok = num("outputPerMTok", FALLBACK_OUTPUT_PER_MTOK)

    currency = p.get("currency")
    currency = currency.strip() if isinstance(currency, str) and currency.strip() else "CNY"

    return ProviderPricing(
        currency=currency,
        inputPerMTok=input_per_m_tok,
        outputPerMTok=output_per_m_tok,
        cacheHitEnabled=p.get("cacheHitEnabled", True),
        cacheHitPerMTok=num("cacheHitPerMTok", _round4(input_per_m_tok * 0.25)),
        cacheWriteEnabled=p.get("cacheWriteEnabled", False),
        cacheWritePerMTok=num("cacheWritePerMTok", 0),
    )


def _empty_file() -> dict[str, Any]:
    return {"providers": [], "defaultId": "", "defaults": {}}


def _save_raw(data: dict[str, Any]) -> None:
    file = get_config().providers_file
    os.makedirs(os.path.dirname(file), exist_ok=True)
    tmp = str(file) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, file)


def _load_raw() -> dict[str, Any]:
    file = get_config().providers_file
    try:
        with open(file, encoding="utf-8") as f:
            parsed = json.load(f)
    except FileNotFoundError:
        return _empty_file()
    except (OSError, json.JSONDecodeError) as e:
        logger.error("[provider] 配置文件损坏: %s", e)
        return _empty_file()
    if not isinstance(parsed, dict) or not isinstance(parsed.get("providers"), list):
        return _empty_file()
    # 只为内存读取补默认协议，不回写文件（计划 9.1：现有文件不做主动改写）
    for p in parsed["providers"]:
        if isinstance(p, dict) and not p.get("protocol") and _category_of(p) == "text":
            p["protocol"] = "openai"
    parsed.setdefault("defaultId", "")
    return parsed


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 6:
        return "***"
    return f"{key[:3]}***{key[-4:]}"


def _normalize_thinking_config(tc: Any) -> dict[str, Any] | None:
    return tc if isinstance(tc, dict) else None


def _category_of(p: dict[str, Any]) -> str:
    category = p.get("category")
    return category if category in CATEGORIES else "text"


def _providers_of(data: dict[str, Any], category: str) -> list[dict[str, Any]]:
    return [p for p in data["providers"] if isinstance(p, dict) and _category_of(p) == category]


def _effective_defaults(data: dict[str, Any]) -> dict[str, str]:
    """每类默认连接：优先显式配置，否则取该类第一条；旧 defaultId 读作 text 默认。"""
    stored = data.get("defaults")
    stored = stored if isinstance(stored, dict) else {}

    result: dict[str, str] = {}
    for category in CATEGORIES:
        ids = [p.get("id") for p in _providers_of(data, category)]
        candidate = stored.get(category)
        if candidate not in ids:
            candidate = ""
        if category == "text" and not candidate:
            legacy = data.get("defaultId")
            candidate = legacy if legacy in ids else ""
        result[category] = candidate or (ids[0] if ids else "")
    return result


def _sync_defaults(data: dict[str, Any]) -> None:
    """保存前同步 defaults 与旧 defaultId（旧字段始终等于文字模型默认）。"""
    defaults = _effective_defaults(data)
    data["defaults"] = defaults
    data["defaultId"] = defaults["text"]


def _to_provider_obj(p: dict[str, Any]) -> Provider:
    return Provider(
        id=p.get("id", ""),
        name=p.get("name", ""),
        baseUrl=p.get("baseUrl", ""),
        apiKey=p.get("apiKey", ""),
        model=p.get("model", ""),
        protocol=p.get("protocol", "openai"),
        pricing=normalize_pricing(p.get("pricing")),
        thinkingConfig=_normalize_thinking_config(p.get("thinkingConfig")),
    )


def _to_list_item(p: Provider) -> dict[str, Any]:
    data = {
        "id": p.id,
        "name": p.name,
        "baseUrl": p.base_url,
        "model": p.model,
        "protocol": p.protocol,
        "pricing": p.pricing.model_dump(by_alias=True),
        "apiKeyMasked": mask_key(p.api_key),
    }
    if p.thinking_config is not None:
        data["thinkingConfig"] = p.thinking_config
    return data


def _to_connection_item(p: dict[str, Any]) -> dict[str, Any]:
    """对外连接项：只含打码后的密钥，不含任何明文凭证。"""
    category = _category_of(p)
    item: dict[str, Any] = {
        "id": p.get("id", ""),
        "name": p.get("name", ""),
        "category": category,
        "baseUrl": p.get("baseUrl", ""),
        "model": p.get("model", ""),
        "apiKeyMasked": mask_key(p.get("apiKey", "")),
    }
    if category == "text":
        item.update(
            {
                "protocol": p.get("protocol", "openai"),
                "pricing": normalize_pricing(p.get("pricing")).model_dump(by_alias=True),
                "contextWindow": _positive_int(p.get("contextWindow"), DEFAULT_CONTEXT_WINDOW),
                "compressionRatio": _ratio(p.get("compressionRatio"), DEFAULT_COMPRESSION_RATIO),
            }
        )
        if p.get("thinkingConfig") is not None:
            item["thinkingConfig"] = _normalize_thinking_config(p.get("thinkingConfig"))
    elif category == "tts":
        item.update(
            {
                "generation": p.get("generation", DEFAULT_TTS_GENERATION),
                "resourceId": p.get("resourceId", DEFAULT_TTS_RESOURCE_ID),
                "authMode": p.get("authMode", "apiKey"),
                "appId": p.get("appId", ""),
                "accessTokenMasked": mask_key(p.get("accessToken", "")),
            }
        )
    elif category == "asr":
        item.update(
            {
                "resourceId": p.get("resourceId", DEFAULT_ASR_RESOURCE_ID),
                "endpointVariant": p.get("endpointVariant", DEFAULT_ASR_ENDPOINT_VARIANT),
                "authMode": p.get("authMode", "apiKey"),
                "appId": p.get("appId", ""),
                "accessTokenMasked": mask_key(p.get("accessToken", "")),
            }
        )
    return item


def _positive_int(value: Any, default: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return n if n > 0 else default


def _ratio(value: Any, default: float) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    if n <= 0 or n > 1:
        return default
    return _round4(n)


def _default_base_url(category: str, generation: str | None = None) -> str:
    if category == "text":
        return "https://api.deepseek.com/v1"
    if category == "tts":
        return DEFAULT_TTS_BASE_URL_3 if generation != "2.0" else DEFAULT_TTS_BASE_URL_2
    if category == "asr":
        return DEFAULT_ASR_BASE_URL
    return DEFAULT_IMAGE_BASE_URL


def _default_model(category: str, generation: str | None = None) -> str:
    if category == "text":
        return "deepseek-v4-flash"
    if category == "tts":
        return DEFAULT_TTS_MODEL if generation != "2.0" else ""
    if category == "image":
        return DEFAULT_IMAGE_MODEL
    return ""


def _default_name(category: str) -> str:
    return {
        "text": "未命名 Provider",
        "tts": "未命名语音合成",
        "asr": "未命名语音识别",
        "image": "未命名生图",
    }[category]


def _normalize_record(category: str, data: dict[str, Any], *, existing: dict | None) -> dict:
    """新增/更新共用的字段归一化；existing 存在时为更新（空密钥表示不修改）。"""
    old = existing or {}
    name = str(data.get("name") or "").strip() or old.get("name") or _default_name(category)

    generation = str(data.get("generation") or old.get("generation") or DEFAULT_TTS_GENERATION)
    if generation not in TTS_GENERATIONS:
        generation = DEFAULT_TTS_GENERATION

    base_url = str(data.get("baseUrl") or "").strip()
    if not base_url:
        if existing and old.get("baseUrl"):
            base_url = old["baseUrl"]
        else:
            base_url = _default_base_url(category, generation)

    model = str(data.get("model") or "").strip()
    if not model:
        if existing:
            model = old.get("model", "")
        else:
            model = _default_model(category, generation)

    record: dict[str, Any] = {
        "id": old.get("id") or "conn_" + str(uuid.uuid4()),
        "category": category,
        "name": name,
        "baseUrl": base_url,
        "model": model,
    }

    api_key = data.get("apiKey")
    if isinstance(api_key, str) and api_key.strip():
        record["apiKey"] = api_key.strip()
    else:
        record["apiKey"] = old.get("apiKey", "")

    if category == "text":
        protocol = data.get("protocol") or old.get("protocol") or "openai"
        record["protocol"] = (
            protocol
            if protocol in ("openai", "openai-responses", "anthropic", "gemini")
            else "openai"
        )
        pricing = data.get("pricing")
        merged = {**old.get("pricing", {}), **pricing} if isinstance(pricing, dict) else None
        record["pricing"] = normalize_pricing(merged or old.get("pricing")).model_dump(
            by_alias=True
        )
        record["contextWindow"] = _positive_int(
            data.get("contextWindow", old.get("contextWindow")), DEFAULT_CONTEXT_WINDOW
        )
        record["compressionRatio"] = _ratio(
            data.get("compressionRatio", old.get("compressionRatio")),
            DEFAULT_COMPRESSION_RATIO,
        )
        if "thinkingConfig" in data:
            record["thinkingConfig"] = _normalize_thinking_config(data["thinkingConfig"])
        elif old.get("thinkingConfig") is not None:
            record["thinkingConfig"] = old["thinkingConfig"]
        return record

    auth_mode = str(data.get("authMode") or old.get("authMode") or "apiKey")
    record["authMode"] = auth_mode if auth_mode in AUTH_MODES else "apiKey"
    record["appId"] = str(data.get("appId") if "appId" in data else old.get("appId", "")).strip()

    access_token = data.get("accessToken")
    if isinstance(access_token, str) and access_token.strip():
        record["accessToken"] = access_token.strip()
    else:
        record["accessToken"] = old.get("accessToken", "")

    if category == "tts":
        record["generation"] = generation
        record["resourceId"] = (
            str(data.get("resourceId") or old.get("resourceId") or DEFAULT_TTS_RESOURCE_ID).strip()
            or DEFAULT_TTS_RESOURCE_ID
        )
    elif category == "asr":
        record["resourceId"] = (
            str(data.get("resourceId") or old.get("resourceId") or DEFAULT_ASR_RESOURCE_ID).strip()
            or DEFAULT_ASR_RESOURCE_ID
        )
        variant = str(
            data.get("endpointVariant")
            or old.get("endpointVariant")
            or DEFAULT_ASR_ENDPOINT_VARIANT
        )
        record["endpointVariant"] = (
            variant if variant in ASR_ENDPOINT_VARIANTS else DEFAULT_ASR_ENDPOINT_VARIANT
        )
    return record


# ----------------------------- 读取（旧接口：文字模型） -----------------------------


def list_provider_items() -> dict[str, Any]:
    """返回文字模型打码后的列表 + 默认 id（给 v2 前端用，契约保持不变）。"""
    data = _load_raw()
    items = [_to_list_item(_to_provider_obj(p)) for p in _providers_of(data, "text")]
    return {"providers": items, "defaultId": _effective_defaults(data)["text"]}


def get_provider(id_: str) -> Provider | None:
    data = _load_raw()
    for p in _providers_of(data, "text"):
        if p.get("id") == id_:
            return _to_provider_obj(p)
    return None


def get_default_provider() -> Provider | None:
    data = _load_raw()
    default_id = _effective_defaults(data)["text"]
    for p in _providers_of(data, "text"):
        if p.get("id") == default_id:
            return _to_provider_obj(p)
    return None


def resolve_provider(id_: str | None) -> Provider | None:
    """id 为空或找不到 → 回落默认文字模型（容错，与 TS 一致）。"""
    if id_:
        found = get_provider(id_)
        if found:
            return found
        logger.warning("[provider] id=%s 不存在，回落到默认 Provider", id_)
    return get_default_provider()


# ----------------------------- 写入（旧接口：文字模型） -----------------------------


def add_provider(data: ProviderFormData) -> Provider:
    file = _load_raw()
    record = _normalize_record(
        "text",
        {
            "name": data.name.strip(),
            "baseUrl": data.base_url.strip(),
            "apiKey": data.api_key.strip(),
            "model": data.model.strip(),
            "protocol": data.protocol,
            "pricing": data.pricing,
            "thinkingConfig": data.thinking_config,
        },
        existing=None,
    )
    file["providers"].append(record)
    _sync_defaults(file)
    _save_raw(file)
    return _to_provider_obj(record)


def update_provider(id_: str, data: dict[str, Any]) -> Provider | None:
    file = _load_raw()
    idx = next(
        (
            i
            for i, p in enumerate(file["providers"])
            if p.get("id") == id_ and _category_of(p) == "text"
        ),
        None,
    )
    if idx is None:
        return None
    old = file["providers"][idx]
    new = _normalize_record("text", data, existing=old)
    file["providers"][idx] = new
    _sync_defaults(file)
    _save_raw(file)
    return _to_provider_obj(new)


def delete_provider(id_: str) -> tuple[bool, str | None]:
    file = _load_raw()
    if not any(p.get("id") == id_ and _category_of(p) == "text" for p in file["providers"]):
        return False, "Provider 不存在"
    if _effective_defaults(file)["text"] == id_:
        return False, "不能删除默认 Provider"
    file["providers"] = [p for p in file["providers"] if p.get("id") != id_]
    _sync_defaults(file)
    _save_raw(file)
    return True, None


def set_default_provider(id_: str) -> bool:
    file = _load_raw()
    if not any(p.get("id") == id_ and _category_of(p) == "text" for p in file["providers"]):
        return False
    defaults = _effective_defaults(file)
    defaults["text"] = id_
    file["defaults"] = defaults
    file["defaultId"] = id_
    _save_raw(file)
    return True


def validate_providers() -> None:
    """启动校验：无 Provider 仅警告不退出（npx 首跑依赖此行为）。

    只读不写：默认连接缺失时按内存回退处理，避免改写现有文件（计划 9.1）。
    """
    data = _load_raw()
    if not _providers_of(data, "text"):
        logger.warning(
            "[provider] 尚未配置任何文字模型连接。请在「设置 → 服务连接」中添加；"
            "配置前无法进行 AI 对话。"
        )


# ----------------------------- 四类服务连接 -----------------------------


def list_connections(category: str | None = None) -> dict[str, Any]:
    """四类连接列表（密钥打码）+ 各类默认 id。"""
    data = _load_raw()
    defaults = _effective_defaults(data)
    items = [
        _to_connection_item(p)
        for p in data["providers"]
        if isinstance(p, dict) and (category is None or _category_of(p) == category)
    ]
    return {"connections": items, "defaults": defaults}


def get_connection(id_: str) -> dict[str, Any] | None:
    """内部使用：返回含真实凭证的完整记录（不得直接响应给前端）。"""
    data = _load_raw()
    for p in data["providers"]:
        if isinstance(p, dict) and p.get("id") == id_:
            return p
    return None


def default_connection(category: str) -> dict[str, Any] | None:
    """内部使用：某类的默认连接完整记录（含真实凭证与代际），无则 None。"""
    data = _load_raw()
    default_id = _effective_defaults(data).get(category, "")
    for p in _providers_of(data, category):
        if p.get("id") == default_id:
            return p
    return None


def connection_item(id_: str) -> dict[str, Any] | None:
    record = get_connection(id_)
    return _to_connection_item(record) if record else None


def add_connection(category: str, data: dict[str, Any]) -> dict[str, Any]:
    file = _load_raw()
    record = _normalize_record(category, data, existing=None)
    file["providers"].append(record)
    _sync_defaults(file)
    _save_raw(file)
    return _to_connection_item(record)


def update_connection(id_: str, data: dict[str, Any]) -> dict[str, Any] | None:
    file = _load_raw()
    idx = next((i for i, p in enumerate(file["providers"]) if p.get("id") == id_), None)
    if idx is None:
        return None
    old = file["providers"][idx]
    category = _category_of(old)
    new = _normalize_record(category, data, existing=old)
    # 切换合成代际时，若地址仍是旧代际的官方地址，同步到新代际默认地址
    if category == "tts" and new.get("generation") != old.get("generation"):
        old_default = _default_base_url("tts", old.get("generation"))
        if old.get("baseUrl") in (old_default, ""):
            new["baseUrl"] = _default_base_url("tts", new.get("generation"))
    file["providers"][idx] = new
    _sync_defaults(file)
    _save_raw(file)
    return _to_connection_item(new)


def delete_connection(id_: str) -> tuple[bool, str | None]:
    file = _load_raw()
    record = next(
        (p for p in file["providers"] if isinstance(p, dict) and p.get("id") == id_), None
    )
    if record is None:
        return False, "服务连接不存在"
    category = _category_of(record)
    if _effective_defaults(file)[category] == id_:
        return False, "不能删除默认连接"
    file["providers"] = [p for p in file["providers"] if p.get("id") != id_]
    _sync_defaults(file)
    _save_raw(file)
    return True, None


def set_default_connection(id_: str) -> bool:
    file = _load_raw()
    record = next(
        (p for p in file["providers"] if isinstance(p, dict) and p.get("id") == id_), None
    )
    if record is None:
        return False
    category = _category_of(record)
    defaults = _effective_defaults(file)
    defaults[category] = id_
    file["defaults"] = defaults
    file["defaultId"] = defaults["text"]
    _save_raw(file)
    return True


def normalize_for_test(category: str, data: dict[str, Any]) -> dict[str, Any]:
    """表单临时凭证 → 可直接交给探测层的完整记录（不落盘）。"""
    return _normalize_record(category, data, existing=None)


def connection_available(record: dict[str, Any]) -> bool:
    """指挥家可见的「可用性」：所需凭证齐全。"""
    category = _category_of(record)
    if category == "text":
        return bool(record.get("apiKey") and record.get("model") and record.get("baseUrl"))
    if category == "image":
        return bool(record.get("apiKey") and record.get("baseUrl") and record.get("model"))
    if record.get("authMode") == "appAccess":
        return bool(record.get("appId") and record.get("accessToken"))
    return bool(record.get("apiKey"))


def list_service_options() -> dict[str, Any]:
    """供指挥家读取的服务选项：只有名称、类别与可用性，不含任何凭证字段。"""
    data = _load_raw()
    defaults = _effective_defaults(data)
    options: dict[str, list[dict[str, Any]]] = {}
    for category in CATEGORIES:
        options[category] = [
            {
                "name": p.get("name", ""),
                "category": category,
                "available": connection_available(p),
                "isDefault": p.get("id") == defaults[category],
            }
            for p in _providers_of(data, category)
        ]
    return {"options": options}
