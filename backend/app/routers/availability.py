"""Availability router — manage tutor availability slots.

Endpoints:
- GET    /availability?tutor_id=...  — public, returns available future slots
- POST   /availability               — admin only, creates one or more slots
- PATCH  /availability/{id}          — admin only, updates a slot
- DELETE /availability/{id}          — admin only, deletes a slot (cancels booking if exists)
- GET    /availability/all?tutor_id= — admin only, all future slots incl. booked/blocked
- POST   /availability/block         — admin only, time off: block free slots in a range
- POST   /availability/unblock       — admin only, reopen blocked slots in a range
- GET    /availability/weekly-hours  — admin only, the regular weekly free hours
- PUT    /availability/weekly-hours  — admin only, replace them (free time is then kept
                                       open automatically, weeks_ahead weeks ahead)
"""
import uuid
from typing import List

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_db, require_role
from app.models.user import User
from app.schemas.availability import (
    SlotCreate,
    SlotResponse,
    SlotUpdate,
    TimeOffRequest,
    TimeOffResult,
    WeeklySchedule,
)
from app.services import availability_service, schedule_service

router = APIRouter(prefix="/availability", tags=["availability"])


@router.get("", response_model=List[SlotResponse])
async def list_available_slots(
    tutor_id: uuid.UUID = Query(..., description="Tutor ID to filter slots"),
    minutes: int = Query(60, description="Lesson length: 30 or 60"),
    db: AsyncSession = Depends(get_db),
) -> List[SlotResponse]:
    """Bookable lesson times for a tutor (public endpoint).

    One item per half-hour start where a lesson of `minutes` fits in a free
    slot; book it with the item's id (the free slot) and start_at.
    """
    return await availability_service.list_available_slots(db, tutor_id, minutes)


@router.get("/all", response_model=List[SlotResponse])
async def list_all_slots(
    tutor_id: uuid.UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("admin")),
) -> List[SlotResponse]:
    return await availability_service.list_all_slots(db, tutor_id)


@router.post("/block", response_model=TimeOffResult)
async def block_time(
    body: TimeOffRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("admin")),
) -> TimeOffResult:
    """Time off: free slots in the range stop showing to students."""
    return TimeOffResult(**await availability_service.block_time(db, body.tutor_id, body.start_at, body.end_at))


@router.post("/unblock", response_model=TimeOffResult)
async def unblock_time(
    body: TimeOffRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("admin")),
) -> TimeOffResult:
    return TimeOffResult(**await availability_service.unblock_time(db, body.tutor_id, body.start_at, body.end_at))


@router.get("/weekly-hours")
async def get_weekly_hours(
    tutor_id: uuid.UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_role("admin")),
) -> dict:
    return await schedule_service.get_schedule(db, tutor_id)


@router.put("/weekly-hours")
async def set_weekly_hours(
    body: WeeklySchedule,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_role("admin")),
) -> dict:
    return await schedule_service.set_schedule(
        db, body.tutor_id, body.timezone, body.weeks_ahead, [h.model_dump() for h in body.hours]
    )


@router.post("", response_model=List[SlotResponse], status_code=201)
async def create_slots(
    body: SlotCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("admin")),
) -> List[SlotResponse]:
    """Create one or more availability slots (admin only).

    Supports optional recurrence configuration to generate weekly
    recurring slots up to 8 weeks ahead.

    - 201 Created on success
    - 403 Forbidden if user is not admin
    - 409 Conflict if any slot overlaps an existing slot
    """
    return await availability_service.create_slots(db, body)


@router.patch("/{slot_id}", response_model=SlotResponse)
async def update_slot(
    slot_id: uuid.UUID,
    body: SlotUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("admin")),
) -> SlotResponse:
    """Update an availability slot (admin only).

    Only provided fields are updated (partial update).

    - 200 OK on success
    - 403 Forbidden if user is not admin
    - 404 Not Found if slot does not exist
    - 409 Conflict if updated times overlap another slot
    """
    return await availability_service.update_slot(db, slot_id, body)


@router.delete("/{slot_id}", status_code=204)
async def delete_slot(
    slot_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("admin")),
) -> None:
    """Delete an availability slot (admin only).

    An active booking on the slot is cancelled (student emailed, refunded if
    paid). Slots with booking history are hidden rather than deleted.

    - 204 No Content on success
    - 403 Forbidden if user is not admin
    - 404 Not Found if slot does not exist
    """
    await availability_service.delete_slot(db, slot_id, actor=current_user)
