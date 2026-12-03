"""Drop the per-database release environment.

Each environment is its own deployment with its own gateway database, so the
release row cannot disagree with the deployment it lives in. The column only
ever held one value and two of its three guarantees were unused.

Revision ID: 0002_release_without_environment
Revises: 0001_initial_schema
Create Date: 2026-12-03 16:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "0002_release_without_environment"
down_revision: Union[str, Sequence[str], None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Dropping the column also drops the check constraint, the
    # (environment, revision) unique constraint and every index on it.
    op.drop_index("desktop_release_current", table_name="desktop_release")
    op.drop_column("desktop_release", "environment")
    op.create_unique_constraint("desktop_release_revision_key", "desktop_release", ["revision"])
    # One current release per database. Every indexed row has superseded = false,
    # so uniqueness on that boolean admits at most one row.
    op.create_index(
        "desktop_release_current",
        "desktop_release",
        ["superseded"],
        unique=True,
        postgresql_where=sa.text("NOT superseded"),
    )


def downgrade() -> None:
    op.drop_index("desktop_release_current", table_name="desktop_release")
    op.drop_constraint("desktop_release_revision_key", "desktop_release", type_="unique")
    # A reintroduced column cannot be NOT NULL without a value for existing rows.
    op.add_column(
        "desktop_release",
        sa.Column("environment", sa.Text(), nullable=False, server_default="dev"),
    )
    op.alter_column("desktop_release", "environment", server_default=None)
    op.create_check_constraint(
        "desktop_release_environment_check", "desktop_release", "environment = 'dev'"
    )
    op.create_unique_constraint(
        "desktop_release_environment_revision_key", "desktop_release", ["environment", "revision"]
    )
    op.create_index(
        "desktop_release_current",
        "desktop_release",
        ["environment"],
        unique=True,
        postgresql_where=sa.text("NOT superseded"),
    )
