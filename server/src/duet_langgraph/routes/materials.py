"""素材接口（第十一章：素材、音色目录——文件与目录读取）。"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse

from ..store import materials

router = APIRouter()


@router.get("/api/materials")
async def list_materials() -> dict:
    return {"materials": materials.list_materials()}


@router.get("/api/materials/{material_id}/file")
async def material_file(material_id: str):
    found = materials.get_material(material_id)
    if found is None:
        return JSONResponse({"error": "素材不存在"}, status_code=404)
    entry, path = found
    media = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return FileResponse(path, media_type=media, filename=str(entry.get("file", material_id)))
