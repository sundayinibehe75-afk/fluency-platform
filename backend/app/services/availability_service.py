"""Availability service — business logic for managing tutor availability slots.

Functions:
- list_available_slots — returns future available slots for a tutor
- create_slots — creates one or more slots (supports recurrence)
- update_slot — updates a single slot (admin only)
- delete_slot — deletes a slot, cancelling any associated booking
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import List

from fastapi import HTTPException, status
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.availability_slot import AvailabilitySlot
from app.models.booking import Booking
from app.schemas.availability import SlotCreate, SlotResponse, SlotUpdate

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _check_overlap(
    new_start: datetime,
    new_end: datetime,
    existing_start: datetime,
    existing_end: datetime,
) -> bool:
    """Return True if two time intervals overlap.

    Overlap detection: new_start < existing_end AND new_end > existing_start
    """
    return new_start < existing_end and new_end > existing_start


async def _find_overlapping_slot(
    db: AsyncSession,
    tutor_id: uuid.UUID,
    start_at: datetime,
    end_at: datetime,
    exclude_slot_id: uuid.UUID | None = None,
) -> AvailabilitySlot | None:
    """Return one existing slot that overlaps the given time range, or None.

    Removed (deleted) slots are kept for history but no longer occupy the
    time, so they are ignored. Several old slots can overlap, so take the
    first instead of expecting exactly one.
    """
    query = select(AvailabilitySlot).where(
        and_(
            AvailabilitySlot.tutor_id == tutor_id,
            AvailabilitySlot.start_at < end_at,
            AvailabilitySlot.end_at > start_at,
            AvailabilitySlot.status != "removed",
        )
    )
    if exclude_slot_id is not None:
        query = query.where(AvailabilitySlot.id != exclude_slot_id)

    result = await db.execute(query.limit(1))
    return result.scalars().first()


def _raise_conflict() -> None:
    """Raise a 409 SLOT_CONFLICT error."""
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={"error": "SLOT_CONFLICT", "detail": "The slot overlaps with an existing slot for this tutor."},
    )


# ---------------------------------------------------------------------------
# Public service functions
# ---------------------------------------------------------------------------


async def list_available_slots(
    db: AsyncSession,
    tutor_id: uuid.UUID,
    minutes: int = 60,
) -> List[SlotResponse]:
    """Bookable lesson times of the given length (30 or 60 minutes).

    Each free slot offers a start on every half hour where the lesson fits,
    e.g. a free 10:00-11:00 gives 10:00 and 10:30 for 30-minute lessons. Each
    item carries the free slot's id (to book with) and the lesson's own
    start/end. Ordered by start time.
    """
    from app.services import slot_service

    slot_service.check_length(minutes)
    now = datetime.now(tz=timezone.utc)
    result = await db.execute(
        select(AvailabilitySlot)
        .where(
            and_(
                AvailabilitySlot.tutor_id == tutor_id,
                AvailabilitySlot.status == "available",
                AvailabilitySlot.end_at > now,
            )
        )
        .order_by(AvailabilitySlot.start_at.asc())
    )
    options = []
    for slot in result.scalars():
        for start in slot_service.lesson_starts(slot, minutes, after=now):
            options.append(
                SlotResponse(
                    id=slot.id,
                    tutor_id=slot.tutor_id,
                    start_at=start,
                    end_at=start + timedelta(minutes=minutes),
                    duration_minutes=minutes,
                    status=slot.status,
                    recurrence_group_id=slot.recurrence_group_id,
                    created_at=slot.created_at,
                )
            )
    options.sort(key=lambda o: o.start_at)
    return options


async def create_slots(
    db: AsyncSession,
    data: SlotCreate,
) -> List[SlotResponse]:
    """Create one or more availability slots.

    If recurrence is provided, generates individual slots for each week
    up to `weeks_ahead` weeks. Each slot is checked for overlaps with
    existing slots for the same tutor.

    Returns the list of created slots.
    Raises HTTP 409 SLOT_CONFLICT if any slot overlaps.
    """
    slots_to_create: list[dict] = []

    if data.recurrence is not None:
        # Generate recurring slots
        recurrence_group_id = uuid.uuid4()
        weeks = data.recurrence.weeks_ahead
        for week in range(weeks):
            offset = timedelta(weeks=week)
            slot_start = data.start_at + offset
            slot_end = data.end_at + offset
            slots_to_create.append({
                "start_at": slot_start,
                "end_at": slot_end,
                "recurrence_group_id": recurrence_group_id,
            })
    else:
        # Single slot
        slots_to_create.append({
            "start_at": data.start_at,
            "end_at": data.end_at,
            "recurrence_group_id": None,
        })

    # A slot must start in the future (catches AM/PM mix-ups like 06:08
    # instead of 18:08, which would otherwise be saved but never shown)
    if slots_to_create[0]["start_at"] <= datetime.now(tz=timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "VALIDATION_ERROR",
                "detail": "This time has already passed. Check the date and AM/PM.",
            },
        )

    # Check for overlaps and create slots
    created_slots: list[AvailabilitySlot] = []
    for slot_data in slots_to_create:
        overlap = await _find_overlapping_slot(
            db,
            tutor_id=data.tutor_id,
            start_at=slot_data["start_at"],
            end_at=slot_data["end_at"],
        )
        if overlap is not None:
            _raise_conflict()

        slot = AvailabilitySlot(
            tutor_id=data.tutor_id,
            start_at=slot_data["start_at"],
            end_at=slot_data["end_at"],
            duration_minutes=data.duration_minutes,
            status="available",
            recurrence_group_id=slot_data["recurrence_group_id"],
        )
        db.add(slot)
        created_slots.append(slot)

    await db.flush()  # Populate IDs and created_at
    return [SlotResponse.model_validate(slot) for slot in created_slots]


async def update_slot(
    db: AsyncSession,
    slot_id: uuid.UUID,
    data: SlotUpdate,
) -> SlotResponse:
    """Update an existing availability slot (admin only).

    Only provided fields are updated. After update, checks for overlaps
    with other slots for the same tutor.

    Raises HTTP 404 if slot not found.
    Raises HTTP 409 SLOT_CONFLICT if updated times overlap another slot.
    """
    result = await db.execute(
        select(AvailabilitySlot).where(AvailabilitySlot.id == slot_id)
    )
    slot = result.scalar_one_or_none()

    if slot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "NOT_FOUND", "detail": "Slot not found."},
        )

    # Apply updates
    if data.start_at is not None:
        slot.start_at = data.start_at
    if data.end_at is not None:
        slot.end_at = data.end_at
    if data.duration_minutes is not None:
        slot.duration_minutes = data.duration_minutes

    # Check for overlaps after update (exclude self)
    overlap = await _find_overlapping_slot(
        db,
        tutor_id=slot.tutor_id,
        start_at=slot.start_at,
        end_at=slot.end_at,
        exclude_slot_id=slot.id,
    )
    if overlap is not None:
        _raise_conflict()

    await db.flush()
    return SlotResponse.model_validate(slot)


async def delete_slot(
    db: AsyncSession,
    slot_id: uuid.UUID,
    actor=None,
) -> None:
    """Remove an availability slot.

    - An active booking on the slot is cancelled first through the normal
      cancellation flow (student is emailed and, if paid, refunded).
    - A slot that has any booking history is hidden (status 'removed') rather
      than deleted, because past bookings and payments still point to it.
    - A slot that was never booked is deleted.

    Raises HTTP 404 if slot not found.
    """
    result = await db.execute(
        select(AvailabilitySlot).where(AvailabilitySlot.id == slot_id)
    )
    slot = result.scalar_one_or_none()

    if slot is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "NOT_FOUND", "detail": "Slot not found."},
        )

    active_result = await db.execute(
        select(Booking).where(
            and_(
                Booking.slot_id == slot_id,
                Booking.status.in_(["confirmed", "pending_payment"]),
            )
        )
    )
    active = active_result.scalar_one_or_none()
    if active is not None and actor is not None:
        from app.services.booking_service import cancel_booking

        await cancel_booking(db, active.id, actor)
    elif active is not None:
        active.status = "cancelled"

    # Deleting future free time means "not available then": remember it so
    # the automatic weekly hours don't put it back
    if slot.status == "available" and active is None and slot.end_at > datetime.now(tz=timezone.utc):
        from app.services import schedule_service

        await schedule_service.add_time_off(db, slot.tutor_id, slot.start_at, slot.end_at)

    history_result = await db.execute(
        select(Booking.id).where(Booking.slot_id == slot_id).limit(1)
    )
    if history_result.first() is not None:
        slot.status = "removed"
        logger.info("Slot hidden (has booking history)", extra={"slot_id": str(slot_id)})
    else:
        await db.delete(slot)
    await db.flush()


async def list_all_slots(db: AsyncSession, tutor_id: uuid.UUID) -> List[SlotResponse]:
    """Admin view: all future slots (available, booked and blocked)."""
    now = datetime.now(tz=timezone.utc)
    result = await db.execute(
        select(AvailabilitySlot)
        .where(
            and_(
                AvailabilitySlot.tutor_id == tutor_id,
                AvailabilitySlot.end_at > now,
                AvailabilitySlot.status != "removed",
            )
        )
        .order_by(AvailabilitySlot.start_at.asc())
    )
    return [SlotResponse.model_validate(s) for s in result.scalars()]


def _check_range(start_at: datetime, end_at: datetime) -> None:
    if end_at <= start_at:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": "VALIDATION_ERROR", "detail": "The end must be after the start."},
        )


async def block_time(
    db: AsyncSession, tutor_id: uuid.UUID, start_at: datetime, end_at: datetime
) -> dict:
    """Time off: hide every free slot that starts in the range.

    Booked lessons in the range are left alone and counted, so the tutor can
    reschedule or cancel them (cancelling as admin always refunds or returns
    the credit).
    """
    _check_range(start_at, end_at)
    in_range = and_(
        AvailabilitySlot.tutor_id == tutor_id,
        AvailabilitySlot.start_at >= start_at,
        AvailabilitySlot.start_at < end_at,
    )
    free = await db.execute(
        select(AvailabilitySlot).where(and_(in_range, AvailabilitySlot.status == "available"))
    )
    changed = 0
    for slot in free.scalars():
        slot.status = "blocked"
        changed += 1
    booked = await db.execute(
        select(AvailabilitySlot.id).where(and_(in_range, AvailabilitySlot.status == "booked"))
    )
    # Remember it, so automatic weekly hours never fill this range
    from app.services import schedule_service

    await schedule_service.add_time_off(db, tutor_id, start_at, end_at)
    await db.flush()
    logger.info("Time off blocked", extra={"tutor_id": str(tutor_id), "slots": changed})
    return {"changed": changed, "booked_lessons_in_range": len(booked.all())}


async def unblock_time(
    db: AsyncSession, tutor_id: uuid.UUID, start_at: datetime, end_at: datetime
) -> dict:
    """Make blocked slots in the range bookable again."""
    _check_range(start_at, end_at)
    result = await db.execute(
        select(AvailabilitySlot).where(
            and_(
                AvailabilitySlot.tutor_id == tutor_id,
                AvailabilitySlot.start_at >= start_at,
                AvailabilitySlot.start_at < end_at,
                AvailabilitySlot.status == "blocked",
            )
        )
    )
    from app.services import slot_service

    changed = 0
    for slot in result.scalars().all():
        if slot.status == "blocked":  # may already be joined into a neighbour
            await slot_service.release(db, slot)
            changed += 1
    # Forget the time off and let the weekly hours fill the range again
    from app.services import schedule_service

    await schedule_service.remove_time_off(db, tutor_id, start_at, end_at)
    changed += await schedule_service.fill_availability(db, tutor_id)
    await db.flush()
    return {"changed": changed, "booked_lessons_in_range": 0}
