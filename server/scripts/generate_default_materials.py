"""生成默认素材（八张辩手立绘 + 一张辩论室背景）并压缩入包。

用法（仓库根或 server/ 下）::

    uv run python scripts/generate_default_materials.py            # 生成缺的全部
    uv run python scripts/generate_default_materials.py --only portrait-zheng1
    uv run python scripts/generate_default_materials.py --force    # 全部重生成

- 密钥取数据目录 providers.json 里「生图」类别的默认连接（服务设置里配置），
  不经命令行、不打印、不写日志。
- 产物写入 `src/duet_langgraph/resources/materials/` 并更新 manifest.json（随包发布）。
- 立绘压缩到长边 768、背景压到 1920×1080（T-7）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

# DATA_DIR 需在导入 config 前生效
if _data_dir := os.environ.get("DUET_DATA_DIR"):
    os.environ.setdefault("DATA_DIR", _data_dir)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from duet_langgraph.ai import image as image_client  # noqa: E402
from duet_langgraph.store import image_ops  # noqa: E402
from duet_langgraph.store import providers as provider_store  # noqa: E402

RESOURCES = Path(__file__).resolve().parent.parent / "src" / "duet_langgraph" / "resources"
SPEC = RESOURCES / "default_materials.json"
OUT_DIR = RESOURCES / "materials"
MANIFEST = OUT_DIR / "manifest.json"


def resolve_image_record() -> dict[str, Any]:
    listing = provider_store.list_connections("image")
    default_id = listing["defaults"].get("image", "")
    if not default_id:
        raise SystemExit(
            "数据目录里没有「生图」类别的默认连接。请先在应用「服务设置 → 生图」里"
            "配置并设为默认（或用 DUET_DATA_DIR 指向含该配置的数据目录）。"
        )
    record = provider_store.get_connection(default_id)
    if not record:
        raise SystemExit(f"默认生图连接不存在：{default_id}")
    if not provider_store.connection_available(record):
        raise SystemExit("默认生图连接配置不完整（缺密钥），请到服务设置补全。")
    return record


def build_prompt(item: dict[str, Any], spec: dict[str, Any]) -> str:
    return f"{item.get('figure', '')}。{spec['stylePrefix']}。"


def load_manifest() -> list[dict[str, Any]]:
    if MANIFEST.is_file():
        with open(MANIFEST, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
    return []


def save_manifest(entries: list[dict[str, Any]]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with open(MANIFEST, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2)
        f.write("\n")


async def generate_one(
    record: dict[str, Any], item: dict[str, Any], prompt: str, *, transparent: bool, size: str
) -> bytes:
    raw, meta = await image_client.generate(record, prompt, size=size, transparent=transparent)
    if item["kind"] == "portrait":
        data = image_ops.fit_long_edge(raw, PORTRAIT_LONG_EDGE)
    else:
        data = image_ops.fit_exact(raw, 1920, 1080)
    print(f"[ok] {item['id']} <- 模型 {meta.get('model')}，{len(data)} 字节")
    return data


PORTRAIT_LONG_EDGE = 768


async def main_async(args: argparse.Namespace) -> int:
    spec = json.loads(SPEC.read_text(encoding="utf-8"))
    record = resolve_image_record()
    items: list[dict[str, Any]] = list(spec["portraits"]) + [spec["background"]]
    if args.only:
        wanted = set(args.only)
        items = [i for i in items if i["id"] in wanted]
        missing = wanted - {i["id"] for i in items}
        if missing:
            raise SystemExit(f"未知的素材 id：{sorted(missing)}")

    manifest = load_manifest()
    by_id = {e["id"]: e for e in manifest if isinstance(e, dict)}
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    for item in items:
        out_path = OUT_DIR / item["file"]
        existing = by_id.get(item["id"])
        if out_path.is_file() and existing and not args.force:
            print(f"[skip] {item['id']} 已存在（--force 重生成）")
            continue
        transparent = item["kind"] == "portrait"
        size = spec["portraitSize"] if transparent else spec["backgroundSize"]
        prompt = (
            build_prompt(item, spec)
            if transparent
            else str(item.get("prompt") or build_prompt(item, spec))
        )
        data = await generate_one(record, item, prompt, transparent=transparent, size=size)
        out_path.write_bytes(data)
        entry = {
            "id": item["id"],
            "name": item["name"],
            "kind": item["kind"],
            "file": item["file"],
            "origin": "builtin",
            "prompt": prompt,
            "model": record.get("model", ""),
        }
        if existing:
            manifest[manifest.index(existing)] = entry
        else:
            manifest.append(entry)
        save_manifest(manifest)

    print(f"完成：{len(items)} 项，manifest 共 {len(manifest)} 条 → {MANIFEST}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="生成默认素材并压缩入包")
    parser.add_argument("--only", action="append", help="只生成指定 id（可重复）")
    parser.add_argument("--force", action="store_true", help="已存在的也重新生成")
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
