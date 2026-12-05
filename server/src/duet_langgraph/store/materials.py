"""素材存储（阶段 2）。

- 数据目录的 ``materials/`` 子目录存放素材文件与 ``manifest.json``（计划 9.4、第十章）。
- 内置素材随包发布（``resources/materials/``），首次运行播种：文件不覆盖、条目不重复。
- 现场生成的素材走 ``save_generated``，落盘并记录提示词与模型。
- 单进程内用模块级锁串行化 manifest 读写；文件写入用 tmp+rename 原子替换。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ..config import get_config

logger = logging.getLogger(__name__)

MANIFEST_NAME = "manifest.json"
_KINDS = ("portrait", "background", "other")

_lock = threading.Lock()


class MaterialError(Exception):
    """素材读写失败。"""


def materials_dir() -> Path:
    return get_config().data_root / "materials"


def builtin_dir() -> Path:
    """包内内置素材目录（只读）。"""
    return Path(__file__).resolve().parent.parent / "resources" / "materials"


def _manifest_path() -> Path:
    return materials_dir() / MANIFEST_NAME


def _read_manifest() -> list[dict[str, Any]]:
    try:
        with open(_manifest_path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as e:
        logger.error("[materials] manifest 读取失败: %s", e)
        return []
    return data if isinstance(data, list) else []


def _write_manifest(entries: list[dict[str, Any]]) -> None:
    materials_dir().mkdir(parents=True, exist_ok=True)
    tmp = str(_manifest_path()) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _manifest_path())


def _load_builtin_manifest() -> list[dict[str, Any]]:
    try:
        with open(builtin_dir() / MANIFEST_NAME, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as e:
        logger.error("[materials] 内置 manifest 读取失败: %s", e)
        return []
    return data if isinstance(data, list) else []


def seed_builtins() -> int:
    """播种内置素材（幂等）：缺什么拷什么，manifest 条目按 id 合并、不覆盖已有。"""
    with _lock:
        src_dir = builtin_dir()
        builtins = _load_builtin_manifest()
        if not builtins:
            return 0
        materials_dir().mkdir(parents=True, exist_ok=True)
        entries = _read_manifest()
        by_id = {e.get("id"): e for e in entries if isinstance(e, dict)}
        seeded = 0
        for item in builtins:
            if not isinstance(item, dict):
                continue
            file_name = item.get("file")
            if not file_name:
                continue
            src = src_dir / file_name
            dst = materials_dir() / file_name
            if src.is_file() and not dst.exists():
                shutil.copyfile(src, dst)
                seeded += 1
            if item.get("id") and item["id"] not in by_id:
                entry = dict(item)
                entry.setdefault("origin", "builtin")
                entries.append(entry)
        _write_manifest(entries)
        return seeded


def list_materials() -> list[dict[str, Any]]:
    """全部素材元数据（含文件是否存在）。"""
    with _lock:
        entries = _read_manifest()
    out = []
    for e in entries:
        item = dict(e)
        path = materials_dir() / str(e.get("file", ""))
        item["exists"] = path.is_file()
        out.append(item)
    return out


def get_material(id_: str) -> tuple[dict[str, Any], Path] | None:
    """按 id 取元数据与文件路径；不存在或文件缺失返回 None。"""
    with _lock:
        entries = _read_manifest()
    for e in entries:
        if isinstance(e, dict) and e.get("id") == id_:
            path = materials_dir() / str(e.get("file", ""))
            if path.is_file():
                return e, path
            return None
    return None


def save_generated(
    *,
    kind: str,
    name: str,
    data: bytes,
    prompt: str | None = None,
    model: str | None = None,
    ext: str = "png",
) -> dict[str, Any]:
    """保存现场生成的素材：落盘 + manifest 记录提示词与模型（验收 3）。"""
    if kind not in _KINDS:
        raise MaterialError(f"未知素材类型：{kind}")
    if not data:
        raise MaterialError("素材内容为空")
    with _lock:
        materials_dir().mkdir(parents=True, exist_ok=True)
        entry_id = f"gen-{uuid.uuid4().hex[:12]}"
        file_name = f"{entry_id}.{ext}"
        path = materials_dir() / file_name
        tmp = str(path) + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        entry = {
            "id": entry_id,
            "name": name,
            "kind": kind,
            "file": file_name,
            "origin": "generated",
            "prompt": prompt,
            "model": model,
            "createdAt": int(time.time() * 1000),
        }
        entries = _read_manifest()
        entries.append(entry)
        _write_manifest(entries)
        return entry
