"""Automatic availability: weekly hours and remembered time off.

- weekly_hours: the tutor's regular free hours per weekday, in the tutor's
  own time zone (minutes from local midnight). A background job keeps free
  slots created from them a few weeks ahead.
- time_off: ranges the tutor is not available (Time Off, or free time the
  tutor deleted), so the job never refills them.

Revision ID: 0009
Revises: 0008
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "weekly_hours",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tutor_id", UUID(as_uuid=True), sa.ForeignKey("tutors.id", ondelete="CASCADE"), nullable=False),
        sa.Column("weekday", sa.SmallInteger(), nullable=False),  # 0 = Monday
        sa.Column("start_minute", sa.Integer(), nullable=False),
        sa.Column("end_minute", sa.Integer(), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("weekday BETWEEN 0 AND 6", name="ck_weekly_hours_weekday"),
        sa.CheckConstraint("start_minute >= 0 AND end_minute <= 1440 AND start_minute < end_minute",
                           name="ck_weekly_hours_range"),
    )
    op.create_index("ix_weekly_hours_tutor", "weekly_hours", ["tutor_id"])
    op.create_table(
        "time_off",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("tutor_id", UUID(as_uuid=True), sa.ForeignKey("tutors.id", ondelete="CASCADE"), nullable=False),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("start_at < end_at", name="ck_time_off_range"),
    )
    op.create_index("ix_time_off_tutor_end", "time_off", ["tutor_id", "end_at"])


def downgrade() -> None:
    op.drop_index("ix_time_off_tutor_end", table_name="time_off")
    op.drop_table("time_off")
    op.drop_index("ix_weekly_hours_tutor", table_name="weekly_hours")
    op.drop_table("weekly_hours")
