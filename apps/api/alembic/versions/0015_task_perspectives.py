"""Register persona-analyst and store the per-task perspective plan."""

import json

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

_SEED = (
    "Сравни, какие аспекты материала важны для каждой внутренней аналитической перспективы. "
    "Выбирай только коды аспектов и ссылки из переданного контекста. "
    "Отмечай вопросы, которые материал оставляет открытыми."
)


def upgrade() -> None:
    op.add_column("analysis_tasks", sa.Column("perspective_plan", postgresql.JSONB()))
    op.execute(
        sa.text(
            "WITH cfg AS (INSERT INTO ai_skill_configs (slug, active) "
            "VALUES ('persona-analyst', '1.0') RETURNING slug) "
            "INSERT INTO ai_skill_versions (slug, label, ordinal, definition) "
            "SELECT slug, '1.0', 1, CAST(:definition AS JSONB) FROM cfg"
        ).bindparams(definition=json.dumps({"instruction": _SEED}, ensure_ascii=False))
    )


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM analysis_tasks WHERE perspective_plan IS NOT NULL
            ) OR EXISTS (
                SELECT 1 FROM ai_skill_versions WHERE slug = 'persona-analyst' AND label <> '1.0'
            ) OR EXISTS (
                SELECT 1 FROM ai_skill_configs WHERE slug = 'persona-analyst' AND draft IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Cannot remove persona-analyst with recorded history';
            END IF;
        END $$;
    """)
    op.execute("ALTER TABLE ai_skill_versions DISABLE TRIGGER ai_skill_versions_immutable")
    op.execute("""
        WITH removed AS (
            DELETE FROM ai_skill_versions WHERE slug = 'persona-analyst' RETURNING slug
        )
        DELETE FROM ai_skill_configs WHERE slug IN (SELECT slug FROM removed)
    """)
    op.execute("ALTER TABLE ai_skill_versions ENABLE TRIGGER ai_skill_versions_immutable")
    op.drop_column("analysis_tasks", "perspective_plan")
