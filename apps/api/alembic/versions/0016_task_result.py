"""Register editorial result skills and store their immutable task snapshots."""

import json

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

_SEEDS = {
    "plain-language-editor": (
        "Выбери ключевые отрывки, открытые вопросы и подтверждённые записи "
        "для проекта разъяснения. "
        "Выбирай только идентификаторы из переданных данных."
    ),
    "quality-controller": (
        "Проверь связь каждого выбранного сведения с исходным материалом "
        "и утверждённым контекстом. "
        "Считай спорные, несвязанные или неоднозначные сведения непригодными."
    ),
}


def upgrade() -> None:
    op.add_column("analysis_tasks", sa.Column("result_plan", postgresql.JSONB()))
    for slug, instruction in _SEEDS.items():
        op.execute(
            sa.text(
                "WITH cfg AS (INSERT INTO ai_skill_configs (slug, active) "
                "VALUES (:slug, '1.0') RETURNING slug) "
                "INSERT INTO ai_skill_versions (slug, label, ordinal, definition) "
                "SELECT slug, '1.0', 1, CAST(:definition AS JSONB) FROM cfg"
            ).bindparams(slug=slug, definition=json.dumps({"instruction": instruction}))
        )


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM analysis_tasks WHERE result_plan IS NOT NULL
            ) OR EXISTS (
                SELECT 1 FROM ai_skill_versions
                WHERE slug IN ('plain-language-editor', 'quality-controller') AND label <> '1.0'
            ) OR EXISTS (
                SELECT 1 FROM ai_skill_configs
                WHERE slug IN ('plain-language-editor', 'quality-controller') AND draft IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Cannot remove editorial result skills with recorded history';
            END IF;
        END $$;
    """)
    op.execute("ALTER TABLE ai_skill_versions DISABLE TRIGGER ai_skill_versions_immutable")
    op.execute("""
        WITH removed AS (
            DELETE FROM ai_skill_versions
            WHERE slug IN ('plain-language-editor', 'quality-controller') RETURNING slug
        )
        DELETE FROM ai_skill_configs WHERE slug IN (SELECT slug FROM removed)
    """)
    op.execute("ALTER TABLE ai_skill_versions ENABLE TRIGGER ai_skill_versions_immutable")
    op.drop_column("analysis_tasks", "result_plan")
