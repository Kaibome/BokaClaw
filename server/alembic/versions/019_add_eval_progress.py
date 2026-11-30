"""Add eval progress phases and checkpoints

Revision ID: 019
Revises: 018
Create Date: 2026-11-30

Long-horizon evals need intermediate state while they run, not only a terminal
verdict. ``eval_run_phases`` is the timeline (one row per run iteration and per
worker phase, upserted by name) and ``eval_run_checkpoints`` is the append-only
intermediate result log. Both cascade with the eval row.

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "019"
down_revision: Union[str, None] = "018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "eval_run_phases",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column(
            "eval_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("eval_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("phase", sa.String(length=64), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="running"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column(
            "detail",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("eval_id", "phase", "attempt", name="uq_eval_run_phases_eval_phase_attempt"),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'skipped')",
            name="ck_eval_run_phases_status",
        ),
        sa.CheckConstraint("jsonb_typeof(detail) = 'object'", name="ck_eval_run_phases_detail"),
    )
    op.create_index("ix_eval_run_phases_eval_started", "eval_run_phases", ["eval_id", "started_at"])

    op.create_table(
        "eval_run_checkpoints",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column(
            "eval_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("eval_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("jsonb_typeof(payload) = 'object'", name="ck_eval_run_checkpoints_payload"),
    )
    op.create_index("ix_eval_run_checkpoints_eval_created", "eval_run_checkpoints", ["eval_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_eval_run_checkpoints_eval_created", table_name="eval_run_checkpoints")
    op.drop_table("eval_run_checkpoints")
    op.drop_index("ix_eval_run_phases_eval_started", table_name="eval_run_phases")
    op.drop_table("eval_run_phases")
