"""Initial migration: baseline users, skills, and user_skills tables.

Revision ID: 5c84bda9f209
Revises:
Create Date: 2025-11-23 13:14:46.439651

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5c84bda9f209"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create baseline tables on a fresh PostgreSQL database."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "users" not in existing_tables:
        op.create_table(
            "users",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column("email", sa.String(length=255), nullable=False),
            sa.Column("location", sa.String(length=120), nullable=True),
            sa.Column("interest", sa.String(length=120), nullable=True),
            sa.Column("personality", sa.String(length=50), nullable=True),
            sa.Column("commitment_level", sa.Float(), nullable=True),
        )
        op.create_index("ix_users_id", "users", ["id"], unique=False)
        op.create_index("ix_users_email", "users", ["email"], unique=True)

    if "skills" not in existing_tables:
        op.create_table(
            "skills",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("name", sa.String(length=100), nullable=False),
        )
        op.create_index("ix_skills_id", "skills", ["id"], unique=False)
        op.create_index("ix_skills_name", "skills", ["name"], unique=True)

    if "user_skills" not in existing_tables:
        op.create_table(
            "user_skills",
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("skill_id", sa.Integer(), sa.ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True),
        )


def downgrade() -> None:
    """Drop baseline tables."""
    op.drop_table("user_skills")
    op.drop_index("ix_skills_name", table_name="skills")
    op.drop_index("ix_skills_id", table_name="skills")
    op.drop_table("skills")
    op.drop_index("ix_users_email", table_name="users")
    op.drop_index("ix_users_id", table_name="users")
    op.drop_table("users")
