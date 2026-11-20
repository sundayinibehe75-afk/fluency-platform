"""Email the tutor (admin users) when students do something: sign up, book,
cancel, reschedule or buy a plan. Times are shown in the tutor's own time
zone. Never raises: an alert failing must never break the student's action.
"""
import html
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User

logger = logging.getLogger(__name__)


def full_name(user: User) -> str:
    return html.escape(f"{user.first_name or ''} {user.last_name or ''}".strip() or user.email)


def when(dt, tutor: User) -> str:
    """'Tue 25 Nov 2026, 10:00' in the tutor's time zone."""
    from app.core import timefmt

    return f"{timefmt.lesson_date(dt, tutor.timezone)}, {timefmt.lesson_time(dt, tutor.timezone)}"


async def alert(
    db: AsyncSession,
    subject: str,
    heading: str,
    body,  # str, or a function(tutor) -> str for tutor-specific times
    button_label: str = "Open dashboard",
    path: str = "/admin",
) -> None:
    from app.core.config import settings
    from app.services.notification_service import send_email_later

    try:
        tutors = (
            await db.execute(select(User).where(User.role == "admin"))
        ).scalars().all()
        for tutor in tutors:
            send_email_later(
                to=tutor.email,
                template_name="plan_notice",
                context={
                    "subject": subject,
                    "heading": heading,
                    "first_name": html.escape(tutor.first_name or "there"),
                    "body_text": body(tutor) if callable(body) else body,
                    "button_label": button_label,
                    "button_url": f"{settings.frontend_url}{path}",
                },
            )
    except Exception:
        logger.exception("Failed to send tutor alert", extra={"subject": subject})


GOALS = {
    "exam": "pass an exam",
    "work": "German for work",
    "study": "study in Germany",
    "daily_life": "everyday life and travel",
    "family": "family, partner or moving",
    "other": "something else",
}

KINDS = {"single": "single lesson (paid)", "plan": "plan lesson", "trial": "free trial lesson"}
