"""角色库文件（JSON，T-4）：角色预设、玩法预设。

- 内置内容首次运行播种到数据目录 library.json，之后归用户所有、不再覆盖。
- 迁移条款（第十章）：其他环境里识别到旧结构（v2 的话题/世界观素材库）时，
  自动改名为备份文件后新建空库。
- 单进程内模块锁串行化；tmp+rename 原子写。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

from ..config import get_config
from .library_data import default_library

logger = logging.getLogger(__name__)

_lock = threading.Lock()

# 旧 v2 素材库的顶层键（识别用）
_OLD_KEYS = {"characterTemplates", "topicTemplates", "worldviewTemplates", "character_templates"}


def library_file() -> Path:
    return get_config().data_root / "library.json"


def _read_raw() -> dict[str, Any]:
    path = library_file()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as e:
        logger.error("[library] 角色库读取失败：%s", e)
        return {}
    if isinstance(data, dict) and _OLD_KEYS & set(data.keys()):
        # 旧 v2 素材库结构：改名备份后新建（第十章迁移条款）
        backup = path.with_suffix(".bak-v2.json")
        try:
            os.replace(path, backup)
            logger.info("[library] 检测到旧素材库结构，已备份为 %s", backup.name)
        except OSError:
            pass
        return {}
    return data if isinstance(data, dict) else {}


def _write_raw(data: dict[str, Any]) -> None:
    path = library_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def seed_builtins() -> int:
    """首次运行播种内置角色与玩法预设（幂等：按 id 合并，不覆盖已有条目）。"""
    with _lock:
        data = _read_raw()
        builtins = default_library()
        seeded = 0
        characters = data.setdefault("characters", [])
        presets = data.setdefault("presets", [])
        have_char = {c.get("id") for c in characters}
        for c in builtins["characters"]:
            if c["id"] not in have_char:
                characters.append(c)
                seeded += 1
        have_preset = {p.get("id") for p in presets}
        for p in builtins["presets"]:
            if p["id"] not in have_preset:
                presets.append(p)
                seeded += 1
        data.setdefault("version", 1)
        _write_raw(data)
        return seeded


def list_characters() -> list[dict[str, Any]]:
    with _lock:
        return list(_read_raw().get("characters", []))


def get_character(character_id: str) -> dict[str, Any] | None:
    return next((c for c in list_characters() if c.get("id") == character_id), None)


def save_character(character: dict[str, Any]) -> dict[str, Any]:
    """保存角色预设（总是确认后调用；阶段 9 指挥家写入）。"""
    with _lock:
        data = _read_raw()
        characters = data.setdefault("characters", [])
        existing = next(
            (i for i, c in enumerate(characters) if c.get("id") == character["id"]), None
        )
        if existing is None:
            characters.append(character)
        else:
            characters[existing] = character
        _write_raw(data)
    return character


def update_character(character_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
    """按编号更新角色预设的给定字段（F-17）；不存在返回 None。"""
    with _lock:
        data = _read_raw()
        for c in data.setdefault("characters", []):
            if c.get("id") == character_id:
                c.update(changes)
                _write_raw(data)
                return dict(c)
    return None


def delete_character(character_id: str) -> bool:
    """按编号删除角色预设（F-17）；引用它的槽位在建局时回落内置角色。"""
    with _lock:
        data = _read_raw()
        characters = data.setdefault("characters", [])
        remaining = [c for c in characters if c.get("id") != character_id]
        if len(remaining) == len(characters):
            return False
        data["characters"] = remaining
        _write_raw(data)
    return True


def list_presets() -> list[dict[str, Any]]:
    with _lock:
        return list(_read_raw().get("presets", []))


def get_preset(preset_id: str) -> dict[str, Any] | None:
    return next((p for p in list_presets() if p.get("id") == preset_id), None)


def save_preset(preset: dict[str, Any]) -> dict[str, Any]:
    with _lock:
        data = _read_raw()
        presets = data.setdefault("presets", [])
        existing = next((i for i, p in enumerate(presets) if p.get("id") == preset["id"]), None)
        if existing is None:
            presets.append(preset)
        else:
            presets[existing] = preset
        _write_raw(data)
    return preset


def update_preset(preset_id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
    """按编号修改玩法预设的给定字段（F-20）；内置预设同样可改。"""
    with _lock:
        data = _read_raw()
        for p in data.setdefault("presets", []):
            if p.get("id") == preset_id:
                p.update(changes)
                _write_raw(data)
                return dict(p)
    return None


def delete_preset(preset_id: str) -> bool:
    """按编号删除玩法预设（F-20）；内置预设同样可删，已建对局不受影响。"""
    with _lock:
        data = _read_raw()
        presets = data.setdefault("presets", [])
        remaining = [p for p in presets if p.get("id") != preset_id]
        if len(remaining) == len(presets):
            return False
        data["presets"] = remaining
        _write_raw(data)
    return True
