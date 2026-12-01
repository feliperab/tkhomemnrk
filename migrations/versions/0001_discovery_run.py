"""Store discovery evidence by site and snapshot."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001_discovery_run"
down_revision = None


def upgrade():
    op.create_table(
        "discovery_run",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("site", sa.String(512), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("inventory", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
    )
    op.create_index("ix_discovery_run_site", "discovery_run", ["site"])


def downgrade():
    op.drop_index("ix_discovery_run_site", table_name="discovery_run")
    op.drop_table("discovery_run")
