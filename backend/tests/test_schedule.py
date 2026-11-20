"""Automatic availability from weekly hours, time off, tutor alerts and
admin messaging. Needs TEST_DATABASE_URL (PostgreSQL)."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from tests.test_booking_flow import (  # noqa: F401  (fixtures are used by name)
    _now,
    _tutor,
    _user,
    db,
    migrated_database,
    pytestmark,
)
from tests.test_plans_credits import _quiet

LAGOS = "Africa/Lagos"
EVERY_DAY_9_TO_11 = [{"weekday": d, "start": "09:00", "end": "11:00"} for d in range(7)]


async def _free(db, tutor_id):
    from app.models.availability_slot import AvailabilitySlot

    rows = await db.execute(
        select(AvailabilitySlot.start_at, AvailabilitySlot.end_at)
        .where(AvailabilitySlot.tutor_id == tutor_id, AvailabilitySlot.status == "available")
        .order_by(AvailabilitySlot.start_at)
    )
    return [tuple(r) for r in rows.all()]


async def test_weekly_hours_fill_the_calendar_ahead_and_never_twice(db):
    from app.services import schedule_service

    _, tutor = await _tutor(db)
    result = await schedule_service.set_schedule(db, tutor.id, LAGOS, 2, EVERY_DAY_9_TO_11)
    assert result["hours"][0] == {"weekday": 0, "start": "09:00", "end": "11:00"}
    free = await _free(db, tutor.id)
    assert 13 <= len(free) <= 15 and result["created"] == len(free)  # ~2 weeks of days
    for start, end in free:
        local = start.astimezone(ZoneInfo(LAGOS))
        assert (local.hour, local.minute) == (9, 0) and end - start == timedelta(hours=2)
        assert start > _now()

    assert await schedule_service.fill_availability(db, tutor.id) == 0  # nothing new


async def test_booked_lessons_and_time_off_are_never_filled(db):
    from app.services import availability_service, booking_service, schedule_service

    _, tutor = await _tutor(db)
    student = await _user(db)
    await schedule_service.set_schedule(db, tutor.id, LAGOS, 2, EVERY_DAY_9_TO_11)
    free = await _free(db, tutor.id)
    day1, day2 = free[1], free[2]

    # A student books 09:30-10:00 on day 1
    from app.models.availability_slot import AvailabilitySlot

    slot = (
        await db.execute(select(AvailabilitySlot).where(AvailabilitySlot.start_at == day1[0]))
    ).scalar_one()
    await booking_service.create_booking(
        db, student.id, slot.id, "single", start_at=day1[0] + timedelta(minutes=30), minutes=30
    )
    # Day 2 is time off
    await availability_service.block_time(db, tutor.id, day2[0], day2[1])

    assert await schedule_service.fill_availability(db, tutor.id) == 0
    free_now = await _free(db, tutor.id)
    assert day2 not in free_now
    assert (day1[0], day1[0] + timedelta(minutes=30)) in free_now  # rest of day 1 still free


async def test_deleted_free_time_is_not_refilled_and_unblock_reopens(db):
    from app.models.availability_slot import AvailabilitySlot
    from app.services import availability_service, schedule_service

    _, tutor = await _tutor(db)
    await schedule_service.set_schedule(db, tutor.id, LAGOS, 1, EVERY_DAY_9_TO_11)
    start, end = (await _free(db, tutor.id))[0]
    slot = (await db.execute(select(AvailabilitySlot).where(AvailabilitySlot.start_at == start))).scalar_one()
    await availability_service.delete_slot(db, slot.id)
    assert await schedule_service.fill_availability(db, tutor.id) == 0
    assert (start, end) not in await _free(db, tutor.id)

    # Opening the range again brings the weekly hours back
    await availability_service.unblock_time(db, tutor.id, start, end)
    assert (start, end) in await _free(db, tutor.id)


async def test_changing_hours_replaces_unbooked_automatic_time_only(db):
    from app.models.availability_slot import AvailabilitySlot
    from app.services import availability_service, booking_service, schedule_service

    _, tutor = await _tutor(db)
    student = await _user(db)
    await schedule_service.set_schedule(db, tutor.id, LAGOS, 1, EVERY_DAY_9_TO_11)
    first = (await _free(db, tutor.id))[0]
    slot = (await db.execute(select(AvailabilitySlot).where(AvailabilitySlot.start_at == first[0]))).scalar_one()
    booked = await booking_service.create_booking(db, student.id, slot.id, "single", minutes=60)

    # A manually added slot elsewhere is kept
    from app.schemas.availability import SlotCreate

    manual_start = (_now() + timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
    manual_start = manual_start.replace(hour=20)
    await availability_service.create_slots(
        db, SlotCreate(tutor_id=tutor.id, start_at=manual_start, end_at=manual_start + timedelta(hours=1),
                       duration_minutes=60)
    )

    afternoons = [{"weekday": d, "start": "15:00", "end": "16:00"} for d in range(7)]
    result = await schedule_service.set_schedule(db, tutor.id, LAGOS, 1, afternoons)
    assert result["removed"] >= 5
    free = await _free(db, tutor.id)
    held = (first[0], first[0] + timedelta(hours=1))  # the booked lesson (awaiting payment)
    assert held in free
    hours = {s.astimezone(ZoneInfo(LAGOS)).hour for s, e in free if (s, e) != held}
    assert 9 not in hours and 15 in hours
    assert (manual_start, manual_start + timedelta(hours=1)) in free  # manual slot kept
    from app.models.booking import Booking

    assert (await db.get(Booking, booked.id)).status == "pending_payment"  # booking untouched


@pytest.mark.parametrize(
    "hours, message",
    [
        ([{"weekday": 0, "start": "09:15", "end": "11:00"}], "half hours"),
        ([{"weekday": 0, "start": "11:00", "end": "09:00"}], "at least 30 minutes"),
        ([{"weekday": 0, "start": "09:00", "end": "11:00"}, {"weekday": 0, "start": "10:00", "end": "12:00"}],
         "overlap"),
    ],
)
async def test_weekly_hours_validation(db, hours, message):
    from app.services import schedule_service

    _, tutor = await _tutor(db)
    with pytest.raises(HTTPException) as exc:
        await schedule_service.set_schedule(db, tutor.id, LAGOS, 4, hours)
    assert message in exc.value.detail["detail"]


async def test_bad_time_zone_is_refused(db):
    from app.services import schedule_service

    _, tutor = await _tutor(db)
    with pytest.raises(HTTPException):
        await schedule_service.set_schedule(db, tutor.id, "Mars/Olympus", 4, EVERY_DAY_9_TO_11)


# ---------------------------------------------------------------------------
# Tutor alerts
# ---------------------------------------------------------------------------

async def _admin(db):
    from app.models.user import User

    admin = (await db.execute(select(User).where(User.role == "admin"))).scalars().first()
    if admin is None:
        admin, _ = await _tutor(db)
    return admin


async def test_tutor_is_emailed_about_a_new_student(db):
    from unittest.mock import patch

    from app.schemas.auth import RegisterRequest
    from app.services import auth_service

    admin = await _admin(db)
    with patch("app.services.notification_service.send_email_later") as email:
        await auth_service.register_student(
            db,
            RegisterRequest(email="jessica.new@example.com", password="longpassword1", first_name="Jessica",
                            last_name="Test", cefr_level="A2", learning_goal="work"),
        )
    alerts = [c for c in email.call_args_list if c.kwargs["to"] == admin.email]
    assert alerts, "tutor got no alert"
    context = alerts[0].kwargs["context"]
    assert context["subject"] == "New student: Jessica Test"
    assert "Level: A2" in context["body_text"] and "German for work" in context["body_text"]
    assert "/messages?student=" in context["button_url"]


async def test_tutor_is_emailed_when_a_student_cancels_but_not_when_tutor_does(db):
    from unittest.mock import patch

    from app.models.availability_slot import AvailabilitySlot
    from app.services import booking_service

    admin = await _admin(db)
    _, tutor = await _tutor(db)
    for who in ("student", "tutor"):
        student = await _user(db)
        start = (_now() + timedelta(days=3 + (who == "tutor"))).replace(minute=0, second=0, microsecond=0)
        slot = AvailabilitySlot(tutor_id=tutor.id, start_at=start, end_at=start + timedelta(hours=1),
                                duration_minutes=60, status="available")
        db.add(slot)
        await db.flush()
        with _quiet():
            booking = await booking_service.create_booking(db, student.id, slot.id, "trial")
        with patch("app.services.notification_service.send_email_later") as email:
            await booking_service.cancel_booking(db, booking.id, student if who == "student" else admin)
        alerts = [c for c in email.call_args_list if c.kwargs["to"] == admin.email]
        if who == "student":
            assert len(alerts) == 1 and "cancelled" in alerts[0].kwargs["context"]["body_text"]
        else:
            assert alerts == []


async def test_manual_slot_next_to_weekly_hours_is_joined_so_every_start_shows(db):
    """Saturday case: an older manual 09:00-10:00 next to automatic time from
    10:00 hid the 09:30 start for 60-minute lessons."""
    from app.models.availability_slot import AvailabilitySlot
    from app.services import availability_service, schedule_service

    _, tutor = await _tutor(db)
    tz = ZoneInfo(LAGOS)
    day = (datetime.now(tz) + timedelta(days=2)).date()
    nine = datetime(day.year, day.month, day.day, 9, tzinfo=tz).astimezone(timezone.utc)
    db.add(AvailabilitySlot(tutor_id=tutor.id, start_at=nine, end_at=nine + timedelta(hours=1),
                            duration_minutes=60, status="available"))
    db.add(AvailabilitySlot(tutor_id=tutor.id, start_at=nine + timedelta(hours=1), end_at=nine + timedelta(hours=11),
                            duration_minutes=600, status="available"))
    await db.flush()

    weekday = day.weekday()
    await schedule_service.set_schedule(db, tutor.id, LAGOS, 1, [{"weekday": weekday, "start": "09:00", "end": "20:00"}])
    assert (nine, nine + timedelta(hours=11)) in await _free(db, tutor.id)  # one block now
    starts = [o.start_at for o in await availability_service.list_available_slots(db, tutor.id, 60)]
    assert nine + timedelta(minutes=30) in starts

    # Nothing changes on the next run (no churn)
    before = await _free(db, tutor.id)
    await schedule_service.fill_availability(db, tutor.id)
    assert await _free(db, tutor.id) == before
