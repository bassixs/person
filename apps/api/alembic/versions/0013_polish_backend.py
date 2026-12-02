"""Protect material identity, index profile history and store E-040 budget quotes."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


_KINDS = "'validation','lab','understanding','monitor','index','signal','skill_card'"


def _direct_kind(enabled: bool) -> None:
    suffix = ",'direct'" if enabled else ""
    op.drop_constraint(op.f("ck_background_jobs_kind_valid"), "background_jobs", type_="check")
    op.create_check_constraint(
        op.f("ck_background_jobs_kind_valid"), "background_jobs", f"kind IN ({_KINDS}{suffix})"
    )


def upgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM knowledge_items WHERE archived_at IS NULL
                GROUP BY sha256 HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION '0013: reconcile duplicate active material SHA before upgrading';
            END IF;
            IF EXISTS (
                SELECT 1 FROM persona_interview_sessions WHERE status = 'active'
                GROUP BY persona_id HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION '0013: reconcile multiple active sessions before upgrading';
            END IF;
        END $$;
    """)
    _direct_kind(True)
    op.add_column("background_jobs", sa.Column("direct_response", postgresql.JSONB()))
    op.create_index(
        "uq_jobs_direct_action",
        "background_jobs",
        ["domain_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'direct'"),
    )
    op.create_index(
        "uq_interview_active_persona",
        "persona_interview_sessions",
        ["persona_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.add_column("queue_paid_attempts", sa.Column("budget_upper_rub", sa.Numeric(26, 12)))
    op.add_column("queue_paid_attempts", sa.Column("tariff_version", sa.String(128)))
    op.create_check_constraint(
        op.f("ck_queue_paid_attempts_budget_quote_valid"),
        "queue_paid_attempts",
        "(budget_upper_rub IS NULL AND tariff_version IS NULL) OR "
        "(budget_upper_rub IS NOT NULL AND budget_upper_rub >= 0 "
        "AND tariff_version IS NOT NULL)",
    )
    op.create_index(
        "uq_knowledge_items_active_sha",
        "knowledge_items",
        ["sha256"],
        unique=True,
        postgresql_where=sa.text("archived_at IS NULL"),
    )
    op.execute("""
        CREATE INDEX ix_ai_skill_runs_profile_history
        ON ai_skill_runs ((profile_input ->> 'persona_id'), created_at DESC, id DESC)
        WHERE slug = 'persona-profile'
    """)


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM queue_paid_attempts WHERE budget_upper_rub IS NOT NULL)
               OR EXISTS (SELECT 1 FROM background_jobs WHERE kind = 'direct')
            THEN
                RAISE EXCEPTION 'Cannot remove recorded E-040 budget reservations';
            END IF;
        END $$;
    """)
    op.drop_index("uq_interview_active_persona", table_name="persona_interview_sessions")
    op.drop_index("uq_jobs_direct_action", table_name="background_jobs")
    op.drop_column("background_jobs", "direct_response")
    _direct_kind(False)
    op.drop_constraint(
        op.f("ck_queue_paid_attempts_budget_quote_valid"), "queue_paid_attempts", type_="check"
    )
    op.drop_column("queue_paid_attempts", "tariff_version")
    op.drop_column("queue_paid_attempts", "budget_upper_rub")
    op.drop_index("ix_ai_skill_runs_profile_history", table_name="ai_skill_runs")
    op.drop_index("uq_knowledge_items_active_sha", table_name="knowledge_items")
