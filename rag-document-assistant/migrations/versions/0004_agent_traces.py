"""Persist case snapshots, incremental agent steps, and terminal outcomes."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision = "0004_agent_traces"
down_revision = "0003_fact_measurements"
branch_labels = None
depends_on = None


def _identity_columns():
    return [
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    ]


def upgrade():
    op.create_table(
        "agent_runs", *_identity_columns(),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("borrower_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("prior_period_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("current_period_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(20), server_default="running", nullable=False),
        sa.Column("snapshot", pg.JSONB(), nullable=False),
        sa.Column("configuration", pg.JSONB(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("termination_reason", sa.String(40)),
        sa.Column("result", pg.JSONB(none_as_null=True)),
        sa.CheckConstraint("status IN ('running', 'finished', 'interrupted')", name="status_values"),
        sa.CheckConstraint(
            "(status = 'running' AND finished_at IS NULL AND termination_reason IS NULL AND result IS NULL) OR "
            "(status = 'finished' AND finished_at IS NOT NULL AND termination_reason IS NOT NULL AND result IS NOT NULL) OR "
            "(status = 'interrupted' AND finished_at IS NOT NULL AND termination_reason IS NOT NULL AND result IS NULL)",
            name="outcome_consistency",
        ),
    )
    op.create_index("ix_agent_runs_tenant_created", "agent_runs", ["tenant_id", "created_at"])
    op.create_table(
        "agent_steps", *_identity_columns(),
        sa.Column("run_id", pg.UUID(as_uuid=True), sa.ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("payload", pg.JSONB(), nullable=False),
        sa.UniqueConstraint("run_id", "sequence", name="uq_agent_steps_run_sequence"),
        sa.UniqueConstraint("run_id", "kind", "number", name="uq_agent_steps_run_operation"),
        sa.CheckConstraint("sequence > 0 AND number > 0", name="positive_order"),
        sa.CheckConstraint("kind IN ('model', 'tool')", name="kind_values"),
        sa.CheckConstraint("status IN ('started', 'completed')", name="status_values"),
    )


def downgrade():
    op.drop_table("agent_steps")
    op.drop_index("ix_agent_runs_tenant_created", table_name="agent_runs")
    op.drop_table("agent_runs")
