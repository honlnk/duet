"""health 路由。"""

from __future__ import annotations

import time

from fastapi import APIRouter

from ..config import get_config
from ..store import providers

router = APIRouter()


@router.get("/api/health")
async def health() -> dict:
    cfg = get_config()
    items = providers.list_provider_items()
    return {
        "status": "ok",
        "ts": int(time.time() * 1000),
        "env": cfg.env,
        "providerCount": len(items["providers"]),
        "hasDefaultProvider": bool(items["defaultId"]),
    }
