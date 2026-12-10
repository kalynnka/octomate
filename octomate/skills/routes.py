"""The signed-in user's installed standard skills and their original files."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile
from pydantic import UUID7

from octomate.auth import browser_request, current_user
from octomate.dependencies import skill_manager
from octomate.managers.skills import SkillManager
from octomate.schemas.skills import (
    Skill,
    SkillInstallRequest,
    SkillPack,
)
from octomate.schemas.user import User

skill_router = APIRouter(
    prefix="/api/skills", tags=["skills"], dependencies=[Depends(browser_request)]
)


@skill_router.get("", response_model=list[Skill])
async def list_skills(
    user: Annotated[User, Depends(current_user)],
    manager: Annotated[SkillManager, Depends(skill_manager)],
) -> list[Skill]:
    return await manager.list(user.id)


@skill_router.get("/packs", response_model=list[SkillPack])
async def list_packs(
    user: Annotated[User, Depends(current_user)],
    manager: Annotated[SkillManager, Depends(skill_manager)],
) -> list[SkillPack]:
    return await manager.list_packs(user.id)


@skill_router.post("", status_code=201, response_model=SkillPack)
async def install_skill(
    body: SkillInstallRequest,
    user: Annotated[User, Depends(current_user)],
    manager: Annotated[SkillManager, Depends(skill_manager)],
) -> SkillPack:
    try:
        return await manager.install_from_github(user.id, body)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@skill_router.post("/upload", status_code=201, response_model=SkillPack)
async def upload_skill(
    package: UploadFile,
    user: Annotated[User, Depends(current_user)],
    manager: Annotated[SkillManager, Depends(skill_manager)],
) -> SkillPack:
    data = await package.read(20 * 1024 * 1024 + 1)
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Skill ZIP must be at most 20 MiB")
    try:
        return await manager.install_archive(user.id, data)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@skill_router.get("/{skill_id}/files/{path:path}")
async def read_file(
    skill_id: UUID7,
    path: str,
    user: Annotated[User, Depends(current_user)],
    manager: Annotated[SkillManager, Depends(skill_manager)],
) -> Response:
    try:
        content = await manager.read(user.id, skill_id, path)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return Response(
        content=content,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": "attachment",
        },
    )


@skill_router.delete("/{skill_id}", status_code=204)
async def delete_skill(
    skill_id: UUID7,
    user: Annotated[User, Depends(current_user)],
    manager: Annotated[SkillManager, Depends(skill_manager)],
) -> Response:
    try:
        await manager.delete(user.id, skill_id)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return Response(status_code=204)


@skill_router.delete("/packs/{pack_id}", status_code=204)
async def delete_pack(
    pack_id: UUID7,
    user: Annotated[User, Depends(current_user)],
    manager: Annotated[SkillManager, Depends(skill_manager)],
) -> Response:
    try:
        await manager.delete_pack(user.id, pack_id)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    return Response(status_code=204)
