"""内置音色目录读取（随包发布，只读）。"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

_CATALOG_PATH = Path(__file__).resolve().parent.parent / "resources" / "voices.json"


@lru_cache(maxsize=1)
def _catalog() -> dict[str, Any]:
    try:
        with open(_CATALOG_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {"generations": {}}
    return data if isinstance(data, dict) else {"generations": {}}


def list_voices(generation: str | None = None) -> dict[str, Any]:
    """按代际返回中文音色（两代标识不通用，不能混用）。"""
    generations = _catalog().get("generations") or {}
    if generation in generations:
        entry = generations[generation] or {}
        return {
            "generation": generation,
            "sourceUrl": entry.get("sourceUrl", ""),
            "voices": entry.get("voices", []),
        }
    return {
        "generations": [
            {
                "generation": name,
                "sourceUrl": (entry or {}).get("sourceUrl", ""),
                "voices": (entry or {}).get("voices", []),
            }
            for name, entry in generations.items()
        ]
    }


def default_voice_id(generation: str) -> str:
    """该代际第一个可用音色（用于测试连接时未指定音色）。"""
    entry = (_catalog().get("generations") or {}).get(generation) or {}
    voices = entry.get("voices") or []
    if voices and isinstance(voices[0], dict):
        return str(voices[0].get("id") or "")
    return (
        "multi_female_tuanzi_v3_uranus_bigtts"
        if generation == "3.0"
        else ("zh_female_tuanzi_uranus_bigtts")
    )


def find_voice(voice_id: str) -> dict[str, Any] | None:
    for entry in (_catalog().get("generations") or {}).values():
        for voice in (entry or {}).get("voices") or []:
            if isinstance(voice, dict) and voice.get("id") == voice_id:
                return voice
    return None
