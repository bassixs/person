"""Task-local inputs and durable snapshots for R5 context preparation."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

_KINDS = "'validation','lab','understanding','monitor','index','signal','skill_card','direct'"


def _set_kinds(kinds: str) -> None:
    name = op.f("ck_background_jobs_kind_valid")
    op.drop_constraint(name, "background_jobs", type_="check")
    op.create_check_constraint(name, "background_jobs", f"kind IN ({kinds})")


def upgrade() -> None:
    op.create_table(
        "analysis_tasks",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("started_by_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("selected_topic_id", sa.Uuid()),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("input_digest", sa.String(64), nullable=False),
        sa.Column("skill_snapshot", postgresql.JSONB()),
        sa.Column("result", postgresql.JSONB()),
        sa.Column("error", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("status IN ('queued','running','done','failed')", name="status_valid"),
    )
    op.create_index(op.f("ix_analysis_tasks_started_by_id"), "analysis_tasks", ["started_by_id"])
    op.create_table(
        "analysis_task_materials",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "task_id",
            sa.Uuid(),
            sa.ForeignKey("analysis_tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("extraction_status", sa.String(16), nullable=False),
        sa.Column("extraction_note", sa.Text(), nullable=False),
        sa.Column("file_id", sa.Uuid(), sa.ForeignKey("stored_files.id")),
        sa.UniqueConstraint("task_id", "position"),
        sa.CheckConstraint("role IN ('comment','publication','supplement')", name="role_valid"),
    )
    _set_kinds(f"{_KINDS},'task_context'")


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM analysis_tasks)
                OR EXISTS (SELECT 1 FROM background_jobs WHERE kind = 'task_context')
            THEN
                RAISE EXCEPTION '0014: refusing to discard analysis task history';
            END IF;
        END $$;
    """)
    _set_kinds(_KINDS)
    op.drop_table("analysis_task_materials")
    op.drop_table("analysis_tasks")
