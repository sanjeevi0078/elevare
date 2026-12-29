"""Sprint 5: append-only Policy-as-Code audit log (`policy_decisions`).

Revision ID: 20261229_04
Revises: 20261228_03
Create Date: 2026-12-29
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261229_04"
down_revision: Union[str, Sequence[str], None] = "20261228_03"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "policy_decisions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=True),
        sa.Column("actor_role", sa.String(length=32), nullable=False),
        sa.Column("run_id", sa.String(length=128), nullable=True),
        sa.Column("node", sa.String(length=80), nullable=True),
        sa.Column("tool_name", sa.String(length=100), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("args_sha256", sa.String(length=64), nullable=False),
        sa.Column("effect", sa.String(length=20), nullable=False),
        sa.Column("rule_id", sa.String(length=80), nullable=False),
        sa.Column("reasons", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("error_code", sa.String(length=40), nullable=True),
        sa.Column("policy_version", sa.String(length=40), nullable=False),
        sa.Column("counts_toward_rate_limit", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("resolution", sa.String(length=20), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.CheckConstraint("effect IN ('allow', 'deny', 'require_approval')", name="ck_policy_decisions_effect"),
        sa.CheckConstraint(
            "resolution IS NULL OR resolution IN ('approved', 'rejected', 'executed', 'failed')",
            name="ck_policy_decisions_resolution",
        ),
    )
    # Replay safety: one decision per Tier-2 (tenant, run, idempotency key)
    op.create_index(
        "uq_policy_decisions_tenant_run_key",
        "policy_decisions",
        ["tenant_id", "run_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL AND run_id IS NOT NULL"),
    )
    op.create_index("ix_policy_decisions_rate", "policy_decisions", ["tenant_id", "actor_id", "tool_name", "created_at"])
    op.create_index("ix_policy_decisions_tenant_created", "policy_decisions", ["tenant_id", "created_at"])

    # Append-only: no DELETE; UPDATE may only move resolution forward (approved -> executed/failed).
    op.execute(
        """
        CREATE OR REPLACE FUNCTION policy_decisions_append_only() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'policy_decisions is append-only (DELETE forbidden)';
            END IF;
            IF (NEW.id, NEW.tenant_id, NEW.actor_id, NEW.actor_role, NEW.run_id, NEW.node, NEW.tool_name,
                NEW.idempotency_key, NEW.args_sha256, NEW.effect, NEW.rule_id, NEW.reasons, NEW.error_code,
                NEW.policy_version, NEW.counts_toward_rate_limit, NEW.created_at)
               IS DISTINCT FROM
               (OLD.id, OLD.tenant_id, OLD.actor_id, OLD.actor_role, OLD.run_id, OLD.node, OLD.tool_name,
                OLD.idempotency_key, OLD.args_sha256, OLD.effect, OLD.rule_id, OLD.reasons, OLD.error_code,
                OLD.policy_version, OLD.counts_toward_rate_limit, OLD.created_at) THEN
                RAISE EXCEPTION 'policy_decisions is append-only (only resolution may change)';
            END IF;
            IF OLD.resolution IN ('rejected', 'executed', 'failed') AND NEW.resolution IS DISTINCT FROM OLD.resolution THEN
                RAISE EXCEPTION 'policy_decisions resolution % is final', OLD.resolution;
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_policy_decisions_append_only
        BEFORE UPDATE OR DELETE ON policy_decisions
        FOR EACH ROW EXECUTE FUNCTION policy_decisions_append_only();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_policy_decisions_append_only ON policy_decisions")
    op.execute("DROP FUNCTION IF EXISTS policy_decisions_append_only()")
    op.drop_index("ix_policy_decisions_tenant_created", table_name="policy_decisions")
    op.drop_index("ix_policy_decisions_rate", table_name="policy_decisions")
    op.drop_index("uq_policy_decisions_tenant_run_key", table_name="policy_decisions")
    op.drop_table("policy_decisions")
