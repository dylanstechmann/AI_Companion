"""Character CRUD and avatar generation endpoints."""

from __future__ import annotations

import logging
from pathlib import Path
import re

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from app import config
from app.auth import require_auth
from app.avatar_generator import get_avatar_generator
from app.companion import default_relationship
from app.database import (
    create_character,
    delete_character,
    get_all_characters,
    get_character,
    get_character_relationship,
    reset_character_relationship,
    update_character,
)
from app.http_utils import sanitize_log_value, serve_safe_image
from app.payments import get_payment_service
from app.schemas import (
    Avatar3DGenerateRequest,
    Avatar3DGenerateResponse,
    AvatarGenerateResponse,
    CharacterCreate,
    CharacterResponse,
    CharacterUpdate,
    DetailResponse,
    RelationshipResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Characters"])

# Allow safe Unicode word chars (for legacy pre-upgrade avatar files) while
# blocking path separators, dots, and control chars; serve_safe_image also
# verifies resolved parent containment.
_SAFE_AVATAR_NAME_RE = re.compile(r"^[\w-]{1,128}\.(png|jpg|jpeg|webp|gif)$", re.IGNORECASE)


@router.get("/api/characters", response_model=list[CharacterResponse])
async def list_characters(user: dict = Depends(require_auth)) -> list[dict]:
    """Return all characters with the signed-in account's relationship state."""
    return await get_all_characters(user_id=user["id"])


@router.post(
    "/api/characters",
    response_model=CharacterResponse,
    status_code=201,
)
async def create_new_character(
    body: CharacterCreate,
    user: dict = Depends(require_auth),
) -> dict:
    """Create a custom character."""
    created = await create_character(
        name=body.name,
        description=body.description,
        system_prompt=body.system_prompt,
        avatar_url=body.avatar_url or "",
        appearance_description=body.appearance_description or "",
        avatar_3d_url=body.avatar_3d_url or "",
        companion_mode=body.companion_mode,
        voice_id=body.voice_id,
        model_override=body.model_override,
        greeting=body.greeting,
        starter_prompts=body.starter_prompts,
    )
    created["relationship"] = default_relationship()
    return created


@router.put("/api/characters/{character_id}", response_model=CharacterResponse)
async def update_existing_character(
    character_id: int,
    body: CharacterUpdate,
    user: dict = Depends(require_auth),
) -> dict:
    """Update an existing character's fields."""
    existing = await get_character(character_id)
    if existing is None:
        raise HTTPException(404, "Character not found.")
    updated = await update_character(
        character_id,
        name=body.name,
        description=body.description,
        system_prompt=body.system_prompt,
        avatar_url=body.avatar_url,
        appearance_description=body.appearance_description,
        avatar_3d_url=body.avatar_3d_url,
        companion_mode=body.companion_mode,
        voice_id=body.voice_id,
        model_override=body.model_override,
        greeting=body.greeting,
        starter_prompts=body.starter_prompts,
    )
    if updated is None:
        raise HTTPException(404, "Character not found.")
    updated["relationship"] = await get_character_relationship(character_id, user["id"])
    return updated


@router.get(
    "/api/characters/{character_id}/relationship",
    response_model=RelationshipResponse,
)
async def get_relationship(
    character_id: int,
    user: dict = Depends(require_auth),
) -> dict:
    """Return the signed-in account's companion affection state for a character."""
    existing = await get_character(character_id)
    if existing is None:
        raise HTTPException(404, "Character not found.")
    return await get_character_relationship(character_id, user["id"])


@router.delete(
    "/api/characters/{character_id}/relationship",
    response_model=RelationshipResponse,
)
async def reset_relationship(
    character_id: int,
    user: dict = Depends(require_auth),
) -> dict:
    """Reset the signed-in account's companion affection progress for a character."""
    existing = await get_character(character_id)
    if existing is None:
        raise HTTPException(404, "Character not found.")
    result = await reset_character_relationship(character_id, user["id"])
    logger.info(
        "Companion relationship reset | user_id=%s character_id=%d",
        user.get("id"),
        character_id,
    )
    return result


@router.delete("/api/characters/{character_id}", response_model=DetailResponse)
async def remove_character(character_id: int) -> DetailResponse:
    """Delete a character (refuses to delete defaults)."""
    try:
        success = await delete_character(character_id)
    except ValueError as exc:
        raise HTTPException(403, str(exc)) from exc
    if not success:
        raise HTTPException(404, "Character not found.")
    return DetailResponse(detail="Character deleted.")


@router.post(
    "/api/characters/{character_id}/generate-avatar",
    response_model=AvatarGenerateResponse,
)
async def generate_character_avatar(
    character_id: int,
    user: dict = Depends(require_auth),
) -> AvatarGenerateResponse:
    """Generate a realistic AI avatar for a character based on appearance description."""
    char = await get_character(character_id)
    if not char:
        raise HTTPException(status_code=404, detail="Character not found.")

    description = char.get("appearance_description", "")
    if not description:
        raise HTTPException(
            status_code=400,
            detail="Character has no appearance_description. Add one first.",
        )

    if not config.get_settings().IMAGE_API_KEY.strip():
        raise HTTPException(
            status_code=501,
            detail="Image generation is not configured. Set IMAGE_API_KEY in .env to enable 2D avatar generation.",
        )

    ps = get_payment_service()
    generator = get_avatar_generator()
    async with ps.usage_reservation(user["id"], "avatar_generation") as reservation:
        try:
            avatar_url = await generator.generate(description, char["name"])
        except HTTPException:
            raise
        except ValueError as exc:
            logger.warning(
                "Avatar generation rejected | user_id=%s character_id=%s reason=%s",
                user.get("id"),
                character_id,
                sanitize_log_value(exc, 200),
            )
            raise HTTPException(
                status_code=502,
                detail="Avatar image could not be fetched from the image provider.",
            ) from exc
        except Exception as exc:
            logger.exception(
                "Failed to generate avatar | user_id=%s character_id=%s",
                user.get("id"),
                character_id,
            )
            raise HTTPException(status_code=500, detail="Avatar generation failed.") from exc

        await reservation.commit()
        await update_character(character_id, avatar_url=avatar_url)
        return AvatarGenerateResponse(avatar_url=avatar_url)


@router.post(
    "/api/characters/{character_id}/generate-3d-avatar",
    response_model=Avatar3DGenerateResponse,
)
async def generate_character_3d_avatar(
    character_id: int,
    body: Avatar3DGenerateRequest,
    user: dict = Depends(require_auth),
) -> Avatar3DGenerateResponse:
    """Generate a Ready Player Me 3D avatar (GLB URL) for a character."""
    from app.avatar3d_service import get_avatar3d_service  # noqa: PLC0415

    char = await get_character(character_id)
    if not char:
        raise HTTPException(status_code=404, detail="Character not found.")

    description = body.description or char.get("appearance_description", "") or ""
    gender = body.gender
    service = get_avatar3d_service()
    rpm_configured = bool((getattr(config.get_settings(), "RPM_API_KEY", "") or "").strip())

    async def _generate() -> dict:
        try:
            return await service.generate_avatar_from_description(description, gender=gender)
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception(
                "Failed to generate 3D avatar | user_id=%s character_id=%s",
                user.get("id"),
                character_id,
            )
            raise HTTPException(status_code=500, detail="3D avatar generation failed.") from exc

    def _response(result: dict) -> Avatar3DGenerateResponse:
        return Avatar3DGenerateResponse(
            avatar_url=result["avatar_url"],
            thumbnail_url=result["thumbnail_url"],
            avatar_id=result["avatar_id"],
        )

    if not rpm_configured:
        # No provider key: the service returns a pre-made stock avatar at no cost,
        # so users are not billed (and zero-credit users still get the fallback).
        result = await _generate()
        await update_character(character_id, avatar_3d_url=result["avatar_url"])
        return _response(result)

    ps = get_payment_service()
    async with ps.usage_reservation(user["id"], "avatar_generation") as reservation:
        result = await _generate()
        await reservation.commit()
        await update_character(character_id, avatar_3d_url=result["avatar_url"])
        return _response(result)


@router.get("/api/avatars/{filename}")
async def get_generated_avatar(filename: str) -> FileResponse:
    """Serve a generated avatar image from the active DATA_DIR/avatars directory."""
    settings = config.get_settings()
    return serve_safe_image(
        Path(settings.DATA_DIR) / "avatars",
        filename,
        _SAFE_AVATAR_NAME_RE,
        not_found_detail="Avatar not found.",
    )
