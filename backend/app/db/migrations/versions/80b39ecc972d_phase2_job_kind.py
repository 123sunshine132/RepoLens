"""Distinguish legacy parser tasks, full builds and vector-only continuations."""

import sqlalchemy as sa
from alembic import op

revision = "80b39ecc972d"
down_revision = "0467d2d2c11a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "index_jobs", sa.Column("kind", sa.String(), server_default="PARSE_ONLY", nullable=False)
    )
    op.create_check_constraint(
        "ck_index_job_kind", "index_jobs", "kind IN ('PARSE_ONLY', 'FULL', 'VECTOR_ONLY')"
    )


def downgrade() -> None:
    op.drop_constraint("ck_index_job_kind", "index_jobs", type_="check")
    op.drop_column("index_jobs", "kind")
