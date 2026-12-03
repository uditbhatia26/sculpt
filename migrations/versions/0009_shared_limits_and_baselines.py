"""Limits shared across workers, server-side ATS baselines, and the original resume per generation.

- rate_limit_hits: request counts per caller and window (config/coordination.py)
- leases: one-at-a-time locks such as one generation per account (config/coordination.py)
- ats_baselines: the score "Analyze" produced, used as the "before" score of a generation
- optimized_resumes.original_yaml: the base resume a generation started from

Revision ID: 0009
Revises: 0008
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # On a fresh database the baseline (0001) already built all of this from the models
    insp = sa.inspect(op.get_bind())
    tables = set(insp.get_table_names())

    if "original_yaml" not in {c["name"] for c in insp.get_columns("optimized_resumes")}:
        op.add_column("optimized_resumes", sa.Column("original_yaml", sa.Text(), nullable=True))

    if "ats_baselines" not in tables:
        op.create_table(
            "ats_baselines",
            sa.Column("user_id", postgresql.UUID(as_uuid=True),
                      sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("jd_hash", sa.String(64), primary_key=True),
            sa.Column("resume_hash", sa.String(64), primary_key=True),
            sa.Column("score", sa.Float(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )

    if "rate_limit_hits" not in tables:
        op.create_table(
            "rate_limit_hits",
            sa.Column("bucket", sa.String(32), primary_key=True),
            sa.Column("key", sa.String(128), primary_key=True),
            sa.Column("window_start", sa.BigInteger(), primary_key=True),
            sa.Column("count", sa.Integer(), nullable=False, server_default="0"),
        )

    if "leases" not in tables:
        op.create_table(
            "leases",
            sa.Column("kind", sa.String(32), primary_key=True),
            sa.Column("key", sa.String(64), primary_key=True),
            sa.Column("token", sa.String(64), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade() -> None:
    op.drop_table("leases")
    op.drop_table("rate_limit_hits")
    op.drop_table("ats_baselines")
    op.drop_column("optimized_resumes", "original_yaml")
