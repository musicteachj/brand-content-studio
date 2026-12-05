"""Content history routes: list (with type filter), count, get one, patch, delete.

Every route is scoped by `history_scope`: the owner reaches the whole workspace, a demo
visitor only their own session's work plus the ready-made examples. Another visitor's
generation is a 404, so its existence never leaks; an example is a 403 on PATCH and
DELETE for everyone, the owner included."""
from __future__ import annotations

import logging

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, status
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.database import get_database
from app.models.generation import (
    GenerationCount,
    GenerationPage,
    GenerationResponse,
    GenerationUpdate,
    is_plain_path,
)
from app.models.user import UserInDB
from app.services import generations_service
from app.services.storage_service import build_document_prefix, get_storage
from app.utils.dependencies import get_current_user, get_workspace_or_404, history_scope
from app.utils.errors import ExampleReadOnly

router = APIRouter()
logger = logging.getLogger(__name__)

# PATCH fields an explicit null clears; a null for any other field is ignored.
CLEARABLE_FIELDS = {"image"}


@router.get("", response_model=GenerationPage)
async def list_generations(
    type: str = Query("all", pattern="^(all|text|card|document|post_pack)$"),
    limit: int = Query(24, ge=1, le=100),
    offset: int = Query(0, ge=0),
    workspace: dict = Depends(get_workspace_or_404),
    current_user: UserInDB = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    items, next_offset = await generations_service.list_generations(
        db,
        workspace["_id"],
        type,
        session_id=history_scope(current_user),
        limit=limit,
        offset=offset,
    )
    return GenerationPage(items=items, next_offset=next_offset)


@router.get("/count", response_model=GenerationCount)
async def count_generations(
    workspace: dict = Depends(get_workspace_or_404),
    current_user: UserInDB = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    count = await generations_service.count_generations(
        db, workspace["_id"], session_id=history_scope(current_user)
    )
    return GenerationCount(count=count)


@router.get("/{generation_id}", response_model=GenerationResponse)
async def get_generation(
    generation_id: str,
    workspace: dict = Depends(get_workspace_or_404),
    current_user: UserInDB = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    doc = await generations_service.get_generation(
        db, workspace["_id"], generation_id, session_id=history_scope(current_user)
    )
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Generation not found")
    return generations_service.to_response(doc)


@router.patch("/{generation_id}", response_model=GenerationResponse)
async def update_generation(
    generation_id: str,
    payload: GenerationUpdate,
    workspace: dict = Depends(get_workspace_or_404),
    current_user: UserInDB = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """Attach the selected card image (and, from Phase 1.5, inline field/template
    edits) to a generation's `output`. Allowed for a demo visitor on their own
    session's generations; an example is read-only for everyone."""
    session_id = history_scope(current_user)
    patch = payload.model_dump(exclude_none=True)
    # An explicit null clears only the image ("Remove image", QA-07); a null for
    # any other field is ignored, so it can't wipe the template, copy, or accent.
    for key in CLEARABLE_FIELDS & payload.model_fields_set:
        if getattr(payload, key) is None:
            patch[key] = None
    if not patch:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No fields to update."
        )
    existing = await generations_service.get_generation(
        db, workspace["_id"], generation_id, session_id=session_id
    )
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Generation not found")
    if existing.get("is_example"):
        raise ExampleReadOnly()
    # These fields are card-shaped (image/template/fields/accent). A `card` carries
    # them at the top of `output`; a `post_pack` nests its card under `output.card`.
    # Refuse anything else (text/document); merging would corrupt its shape.
    gen_type = existing.get("type")
    if gen_type == "card":
        nested_key = None
    elif gen_type == "post_pack":
        nested_key = "card"
    else:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only card and post-pack generations can be edited.",
        )
    # The per-card accent must be one of the workspace's own brand-palette colors,
    # never an arbitrary hex (keeps cards on-brand; DESIGN §7).
    accent = patch.get("accent_hex")
    if accent is not None:
        palette = {
            c["hex"].lower()
            for c in (workspace.get("brand_profile") or {}).get("colors") or []
            if isinstance(c, dict) and isinstance(c.get("hex"), str)
        }
        if accent.lower() not in palette:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="accent_hex must be one of the workspace's brand colors.",
            )
    # An uploaded picture must be one of this workspace's own images: its storage key
    # decides which files a delete keeps, so it can't name another workspace's or kind, and
    # the URL the card shows must be that same file (`{ws}/images/{id}/{name}` is served at
    # `/api/workspaces/{ws}/images/file/{id}/{name}`).
    image = payload.image
    if image is not None and image.source == "upload":
        ws = str(workspace["_id"])
        key = image.storage_key or ""
        key_prefix = f"{ws}/images/"
        if (
            not key.startswith(key_prefix)
            or not is_plain_path(key)
            or image.url != f"/api/workspaces/{ws}/images/file/{key.removeprefix(key_prefix)}"
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="The image must be one of this workspace's uploads.",
            )
    doc = await generations_service.update_generation_output(
        db, workspace["_id"], generation_id, patch, nested_key=nested_key, session_id=session_id
    )
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Generation not found")
    return generations_service.to_response(doc)


@router.delete("/{generation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_generation(
    generation_id: str,
    workspace: dict = Depends(get_workspace_or_404),
    current_user: UserInDB = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """Delete a generation and its built files. A demo visitor may delete their own
    session's work; an example is read-only for everyone (403)."""
    session_id = history_scope(current_user)
    existing = await generations_service.get_generation(
        db, workspace["_id"], generation_id, session_id=session_id
    )
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Generation not found")
    if existing.get("is_example"):
        raise ExampleReadOnly()
    ok = await generations_service.delete_generation(
        db, workspace["_id"], generation_id, session_id=session_id
    )
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Generation not found")
    # Its built .docx/.pdf/.pptx go too (they used to stay in storage). Only after
    # the delete succeeded, so the id is a real generation in this workspace, and
    # normalized the way the files were saved (ObjectId accepts uppercase hex).
    # Card images are left alone: an uploaded one may be shared with the brand
    # image library. A cleanup failure is logged, not raised: the generation is
    # already gone, so the delete did succeed.
    prefix = build_document_prefix(str(workspace["_id"]), str(ObjectId(generation_id)))
    try:
        await get_storage().delete_prefix(prefix)
    except Exception:  # noqa: BLE001
        logger.exception("Couldn't remove the files for deleted generation %s", generation_id)
