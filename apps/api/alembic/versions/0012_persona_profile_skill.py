"""Register the managed persona profile skill and store its studio context."""

import json

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

_SEED = (
    "Собери черновик внутреннего аналитического профиля вымышленной персоны. "
    "Выдели сведения из легенды, осторожные гипотезы, пробелы, противоречия и вопросы. "
    "Сохрани границы знаний и редакторские ограничения."
)


def upgrade() -> None:
    op.add_column("ai_skill_runs", sa.Column("profile_input", postgresql.JSONB()))
    op.add_column("ai_skill_runs", sa.Column("profile_review", postgresql.JSONB()))
    op.execute(
        sa.text(
            "WITH config AS (INSERT INTO ai_skill_configs (slug, active) "
            "VALUES ('persona-profile', '1.0') RETURNING slug) "
            "INSERT INTO ai_skill_versions (slug, label, ordinal, definition) "
            "SELECT slug, '1.0', 1, CAST(:definition AS JSONB) FROM config"
        ).bindparams(definition=json.dumps({"instruction": _SEED}, ensure_ascii=False))
    )


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM ai_skill_runs WHERE slug = 'persona-profile')
               OR EXISTS (
                   SELECT 1 FROM ai_skill_versions WHERE slug = 'persona-profile' AND label <> '1.0'
               )
               OR EXISTS (
                   SELECT 1 FROM ai_skill_configs
                   WHERE slug = 'persona-profile' AND draft IS NOT NULL
               )
            THEN
                RAISE EXCEPTION 'Cannot remove persona-profile skill with recorded activity';
            END IF;
        END $$;
    """)
    op.execute("ALTER TABLE ai_skill_versions DISABLE TRIGGER ai_skill_versions_immutable")
    op.execute("""
        WITH deleted AS (
            DELETE FROM ai_skill_versions WHERE slug = 'persona-profile' RETURNING slug
        )
        DELETE FROM ai_skill_configs WHERE slug IN (SELECT slug FROM deleted)
    """)
    op.execute("ALTER TABLE ai_skill_versions ENABLE TRIGGER ai_skill_versions_immutable")
    op.drop_column("ai_skill_runs", "profile_review")
    op.drop_column("ai_skill_runs", "profile_input")
