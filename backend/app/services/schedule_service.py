"""Automatic availability from the tutor's weekly hours.

The tutor sets regular free hours once (e.g. Mon-Fri 09:00-12:00 in
Africa/Lagos). fill_availability() — run hourly and right after the hours are
saved — keeps free slots open for those hours `weeks_ahead` weeks ahead, so
students always find times to book even if the tutor forgets to add them.

It never creates free time where something already is (free, booked or
blocked slots) or during time off. Time off is remembered in the time_off
table: Time Off ranges, and free time the tutor deletes, so a deleted hour is
not refilled an hour later.

Slots it creates carry AUTO_GROUP(tutor) as recurrence_group_id. When the
weekly hours change, the future automatic slots nobody booked are replaced.
"""
import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, status
from sqlalchemy import and_, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_setting import AppSetting
from app.models.availability_slot import AvailabilitySlot
from app.models.booking import Booking
from app.models.schedule import TimeOff, WeeklyHours

logger = logging.getLogger(__name__)

WEEKS_KEY = "availability_weeks_ahead"
DEFAULT_WEEKS = 4
MAX_WEEKS = 12
MIN_FREE = timedelta(minutes=30)
STEP_MINUTES = 30
_AUTO_NAMESPACE = uuid.UUID("6f1c0d5e-3c1b-4f51-9b0e-5a1f0a7e9c21")


def auto_group(tutor_id: uuid.UUID) -> uuid.UUID:
    return uuid.uuid5(_AUTO_NAMESPACE, str(tutor_id))


def _bad(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST, detail={"error": "VALIDATION_ERROR", "detail": detail}
    )


def _minutes(hhmm: str) -> int:
    try:
        hours, mins = hhmm.split(":")
        value = int(hours) * 60 + int(mins)
    except (ValueError, AttributeError):
        raise _bad(f"'{hhmm}' is not a time like 09:30.")
    if not 0 <= value <= 1440:
        raise _bad(f"'{hhmm}' is not a time of day.")
    return value


def _hhmm(minutes: int) -> str:
    return "24:00" if minutes == 1440 else f"{minutes // 60:02d}:{minutes % 60:02d}"


def _subtract(start: datetime, end: datetime, busy: list[tuple[datetime, datetime]]):
    """Parts of [start, end) not covered by any busy interval."""
    free = [(start, end)]
    for b_start, b_end in busy:
        if b_end <= start or b_start >= end:
            continue
        next_free = []
        for f_start, f_end in free:
            if b_end <= f_start or b_start >= f_end:
                next_free.append((f_start, f_end))
                continue
            if f_start < b_start:
                next_free.append((f_start, b_start))
            if b_end < f_end:
                next_free.append((b_end, f_end))
        free = next_free
    return free


async def _weeks_ahead(db: AsyncSession) -> int:
    row = await db.get(AppSetting, WEEKS_KEY)
    try:
        return max(1, min(MAX_WEEKS, int(row.value))) if row else DEFAULT_WEEKS
    except ValueError:
        return DEFAULT_WEEKS


async def get_schedule(db: AsyncSession, tutor_id: uuid.UUID) -> dict:
    rules = (
        await db.execute(
            select(WeeklyHours)
            .where(WeeklyHours.tutor_id == tutor_id)
            .order_by(WeeklyHours.weekday, WeeklyHours.start_minute)
        )
    ).scalars().all()
    return {
        "timezone": rules[0].timezone if rules else None,
        "weeks_ahead": await _weeks_ahead(db),
        "hours": [
            {"weekday": r.weekday, "start": _hhmm(r.start_minute), "end": _hhmm(r.end_minute)} for r in rules
        ],
    }


async def set_schedule(
    db: AsyncSession, tutor_id: uuid.UUID, tz_name: str, weeks_ahead: int, hours: list[dict]
) -> dict:
    """Replace the weekly hours, then refresh the automatic free time."""
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise _bad("Unknown time zone.")
    if not 1 <= weeks_ahead <= MAX_WEEKS:
        raise _bad(f"Choose between 1 and {MAX_WEEKS} weeks.")

    parsed = []
    for item in hours:
        weekday = int(item["weekday"])
        start, end = _minutes(item["start"]), _minutes(item["end"])
        if not 0 <= weekday <= 6:
            raise _bad("Unknown weekday.")
        if start % STEP_MINUTES or end % STEP_MINUTES:
            raise _bad("Use whole or half hours, e.g. 09:00 or 09:30.")
        if end - start < STEP_MINUTES:
            raise _bad("Each period must end at least 30 minutes after it starts.")
        parsed.append((weekday, start, end))
    parsed.sort()
    for (d1, s1, e1), (d2, s2, e2) in zip(parsed, parsed[1:]):
        if d1 == d2 and s2 < e1:
            raise _bad("Two periods on the same day overlap.")

    await db.execute(delete(WeeklyHours).where(WeeklyHours.tutor_id == tutor_id))
    for weekday, start, end in parsed:
        db.add(WeeklyHours(tutor_id=tutor_id, weekday=weekday, start_minute=start, end_minute=end, timezone=tz_name))
    setting = await db.get(AppSetting, WEEKS_KEY)
    if setting is None:
        db.add(AppSetting(key=WEEKS_KEY, value=str(weeks_ahead)))
    else:
        setting.value = str(weeks_ahead)
    await db.flush()

    removed = await _remove_unbooked_auto_slots(db, tutor_id)
    created = await fill_availability(db, tutor_id)
    schedule = await get_schedule(db, tutor_id)
    return {**schedule, "created": created, "removed": removed}


async def _remove_unbooked_auto_slots(db: AsyncSession, tutor_id: uuid.UUID) -> int:
    """Future automatic free slots nobody has booked (replaced on change)."""
    now = datetime.now(timezone.utc)
    slots = (
        await db.execute(
            select(AvailabilitySlot).where(
                AvailabilitySlot.tutor_id == tutor_id,
                AvailabilitySlot.recurrence_group_id == auto_group(tutor_id),
                AvailabilitySlot.status == "available",
                AvailabilitySlot.start_at > now,
            )
        )
    ).scalars().all()
    removed = 0
    for slot in slots:
        bookings = (await db.execute(select(Booking.status).where(Booking.slot_id == slot.id))).scalars().all()
        if any(s in ("pending_payment", "confirmed") for s in bookings):
            continue
        if bookings:
            slot.status = "removed"
        else:
            await db.delete(slot)
        removed += 1
    await db.flush()
    return removed


async def fill_availability(db: AsyncSession, tutor_id: uuid.UUID | None = None) -> int:
    """Create free slots for the weekly hours, `weeks_ahead` weeks ahead.
    Returns how many slots were created."""
    query = select(WeeklyHours)
    if tutor_id is not None:
        query = query.where(WeeklyHours.tutor_id == tutor_id)
    rules = (await db.execute(query)).scalars().all()
    if not rules:
        return 0

    by_tutor: dict = {}
    for rule in rules:
        by_tutor.setdefault(rule.tutor_id, []).append(rule)

    now = datetime.now(timezone.utc)
    horizon = now + timedelta(weeks=await _weeks_ahead(db))
    created = 0
    for tid, tutor_rules in by_tutor.items():
        tz = ZoneInfo(tutor_rules[0].timezone)
        busy = [
            (s, e)
            for s, e in (
                await db.execute(
                    select(AvailabilitySlot.start_at, AvailabilitySlot.end_at).where(
                        AvailabilitySlot.tutor_id == tid,
                        AvailabilitySlot.status != "removed",
                        AvailabilitySlot.end_at > now,
                        AvailabilitySlot.start_at < horizon,
                    )
                )
            ).all()
        ]
        busy += [
            (s, e)
            for s, e in (
                await db.execute(
                    select(TimeOff.start_at, TimeOff.end_at).where(
                        TimeOff.tutor_id == tid, TimeOff.end_at > now, TimeOff.start_at < horizon
                    )
                )
            ).all()
        ]

        today = now.astimezone(tz).date()
        for offset in range((horizon.date() - today).days + 2):
            day: date = today + timedelta(days=offset)
            for rule in tutor_rules:
                if rule.weekday != day.weekday():
                    continue
                midnight = datetime.combine(day, time(0), tzinfo=tz)
                start = (midnight + timedelta(minutes=rule.start_minute)).astimezone(timezone.utc)
                end = (midnight + timedelta(minutes=rule.end_minute)).astimezone(timezone.utc)
                if start <= now or start >= horizon:
                    continue
                for f_start, f_end in _subtract(start, end, busy):
                    if f_end - f_start < MIN_FREE:
                        continue
                    db.add(
                        AvailabilitySlot(
                            tutor_id=tid,
                            start_at=f_start,
                            end_at=f_end,
                            duration_minutes=int((f_end - f_start).total_seconds() // 60),
                            status="available",
                            recurrence_group_id=auto_group(tid),
                        )
                    )
                    busy.append((f_start, f_end))
                    created += 1
                await db.flush()
                await _join_touching_free(db, tid, start, end)

        # Old time off is no longer needed
        await db.execute(delete(TimeOff).where(TimeOff.tutor_id == tid, TimeOff.end_at < now - timedelta(days=1)))
    await db.flush()
    if created:
        logger.info("Automatic free time created", extra={"slots": created})
    return created


async def _join_touching_free(db: AsyncSession, tutor_id: uuid.UUID, start: datetime, end: datetime) -> None:
    """Join free slots that touch inside one weekly-hours period into one,
    e.g. an older manual 09:00-10:00 next to automatic 10:00-20:00. Separate
    blocks would hide lesson starts that cross the join (a 60-minute lesson
    at 09:30). Slots with a booking in progress are left alone."""
    from app.services import slot_service

    slots = (
        await db.execute(
            select(AvailabilitySlot)
            .where(
                AvailabilitySlot.tutor_id == tutor_id,
                AvailabilitySlot.status == "available",
                AvailabilitySlot.start_at >= start,
                AvailabilitySlot.end_at <= end,
            )
            .order_by(AvailabilitySlot.start_at)
        )
    ).scalars().all()
    free = [s for s in slots if not await slot_service.has_active_booking(db, s.id)]

    chains, chain = [], []
    for slot in free:
        if chain and chain[-1].end_at == slot.start_at:
            chain.append(slot)
        else:
            if len(chain) > 1:
                chains.append(chain)
            chain = [slot]
    if len(chain) > 1:
        chains.append(chain)

    for chain in chains:
        joined_start, joined_end = chain[0].start_at, chain[-1].end_at
        for piece in chain:
            await slot_service._retire(db, piece)
        await db.flush()
        db.add(
            AvailabilitySlot(
                tutor_id=tutor_id,
                start_at=joined_start,
                end_at=joined_end,
                duration_minutes=int((joined_end - joined_start).total_seconds() // 60),
                status="available",
                recurrence_group_id=auto_group(tutor_id),
            )
        )
    await db.flush()


async def add_time_off(db: AsyncSession, tutor_id: uuid.UUID, start_at: datetime, end_at: datetime) -> None:
    db.add(TimeOff(tutor_id=tutor_id, start_at=start_at, end_at=end_at))
    await db.flush()


async def remove_time_off(db: AsyncSession, tutor_id: uuid.UUID, start_at: datetime, end_at: datetime) -> None:
    """Forget time off within [start_at, end_at) (trimming ranges that stick out)."""
    overlapping = (
        await db.execute(
            select(TimeOff).where(
                and_(TimeOff.tutor_id == tutor_id, TimeOff.start_at < end_at, TimeOff.end_at > start_at)
            )
        )
    ).scalars().all()
    for record in overlapping:
        for keep_start, keep_end in _subtract(record.start_at, record.end_at, [(start_at, end_at)]):
            db.add(TimeOff(tutor_id=tutor_id, start_at=keep_start, end_at=keep_end))
        await db.delete(record)
    await db.flush()
