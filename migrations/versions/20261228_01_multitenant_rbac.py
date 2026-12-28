"""Add multi-tenant workspaces and RBAC columns to users.

Revision ID: 20261228_01
Revises: 7f73f160f58c
Create Date: 2026-12-28 22:55:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261228_01"
down_revision: Union[str, Sequence[str], None] = "7f73f160f58c"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEFAULT_TENANT_ID = "00000000-0000-0000-0000-000000000001"


def upgrade() -> None:
    """Create tenants table and enforce tenant_id, role, and is_active on users."""
    op.create_table(
        "tenants",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("slug", sa.String(length=120), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
    )
    op.create_index("ix_tenants_slug", "tenants", ["slug"], unique=True)

    # Seed a default workspace so any pre-existing rows backfill cleanly before NOT NULL
    op.execute(
        sa.text(
            "INSERT INTO tenants (id, name, slug) "
            "VALUES (:id, :name, :slug) ON CONFLICT (id) DO NOTHING"
        ).bindparams(id=DEFAULT_TENANT_ID, name="Default Workspace", slug="default")
    )

    op.add_column("users", sa.Column("tenant_id", sa.String(length=36), nullable=True))
    op.execute(
        sa.text("UPDATE users SET tenant_id = :tid WHERE tenant_id IS NULL").bindparams(
            tid=DEFAULT_TENANT_ID
        )
    )
    op.alter_column("users", "tenant_id", existing_type=sa.String(length=36), nullable=False)
    op.create_index("ix_users_tenant_id", "users", ["tenant_id"], unique=False)
    op.create_foreign_key(
        "fk_users_tenant_id",
        "users",
        "tenants",
        ["tenant_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    op.add_column(
        "users",
        sa.Column("role", sa.String(length=32), nullable=False, server_default="founder"),
    )
    op.create_check_constraint(
        "ck_users_role_valid",
        "users",
        "role IN ('founder', 'admin')",
    )

    op.add_column(
        "users",
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )


def downgrade() -> None:
    """Remove multi-tenant and RBAC columns and drop tenants table."""
    op.drop_column("users", "is_active")
    op.drop_constraint("ck_users_role_valid", "users", type_="check")
    op.drop_column("users", "role")
    op.drop_constraint("fk_users_tenant_id", "users", type_="foreignkey")
    op.drop_index("ix_users_tenant_id", table_name="users")
    op.drop_column("users", "tenant_id")
    op.drop_index("ix_tenants_slug", table_name="tenants")
    op.drop_table("tenants")
