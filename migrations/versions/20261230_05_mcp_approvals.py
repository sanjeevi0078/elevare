"""Sprint 6: MCP-originated HITL approvals on `approval_requests`.

- `source` ('agent_graph' | 'mcp'): graph approvals keep `run_id` (FK agent_runs) and
  `thread_id`; MCP approvals come from stateless HTTP calls, so both are NULL and the row is
  keyed on the caller-supplied `mcp_run_id` instead.
- `request_hash`: SHA-256 of the canonical tool arguments shown to the approver. An approved
  MCP call only executes if the re-sent arguments hash to the same value (anti bait-and-switch).
- CHECK `ck_approval_source_shape` makes the two shapes mutually exclusive, so a graph approval
  can never lose its run/thread and an MCP approval can never lack its hash.

Revision ID: 20261230_05
Revises: 20261229_04
Create Date: 2026-12-30
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261230_05"
down_revision: Union[str, Sequence[str], None] = "20261229_04"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SHAPE = (
    "(source = 'agent_graph' AND run_id IS NOT NULL AND thread_id IS NOT NULL AND mcp_run_id IS NULL)"
    " OR (source = 'mcp' AND run_id IS NULL AND mcp_run_id IS NOT NULL AND request_hash IS NOT NULL)"
)


def upgrade() -> None:
    op.add_column(
        "approval_requests",
        sa.Column("source", sa.String(length=16), nullable=False, server_default="agent_graph"),
    )
    op.add_column("approval_requests", sa.Column("mcp_run_id", sa.String(length=128), nullable=True))
    op.add_column("approval_requests", sa.Column("request_hash", sa.String(length=64), nullable=True))
    op.alter_column("approval_requests", "run_id", existing_type=sa.String(length=36), nullable=True)
    op.alter_column("approval_requests", "thread_id", existing_type=sa.String(length=255), nullable=True)
    op.create_check_constraint("ck_approval_source_valid", "approval_requests", "source IN ('agent_graph', 'mcp')")
    op.create_check_constraint("ck_approval_source_shape", "approval_requests", SHAPE)
    op.create_index(
        "uq_approval_tenant_mcp_run_key",
        "approval_requests",
        ["tenant_id", "mcp_run_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("source = 'mcp'"),
    )


def downgrade() -> None:
    # MCP approvals cannot be represented in the Sprint 3 shape (no agent run / thread).
    op.execute("DELETE FROM approval_requests WHERE source = 'mcp'")
    op.drop_index("uq_approval_tenant_mcp_run_key", table_name="approval_requests")
    op.drop_constraint("ck_approval_source_shape", "approval_requests", type_="check")
    op.drop_constraint("ck_approval_source_valid", "approval_requests", type_="check")
    op.alter_column("approval_requests", "thread_id", existing_type=sa.String(length=255), nullable=False)
    op.alter_column("approval_requests", "run_id", existing_type=sa.String(length=36), nullable=False)
    op.drop_column("approval_requests", "request_hash")
    op.drop_column("approval_requests", "mcp_run_id")
    op.drop_column("approval_requests", "source")
