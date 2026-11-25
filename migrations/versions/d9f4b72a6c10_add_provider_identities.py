"""add provider identities for social authentication

Revision ID: d9f4b72a6c10
Revises: c34d1dba9210
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d9f4b72a6c10"
down_revision: Union[str, None] = "c34d1dba9210"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "provider_identities",
        sa.Column("id", sa.UUID(as_uuid=False), nullable=False),
        sa.Column("user_id", sa.UUID(as_uuid=False), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "provider",
            "subject",
            name="uq_provider_identities_provider_subject",
        ),
        sa.UniqueConstraint(
            "provider",
            "user_id",
            name="uq_provider_identities_provider_user",
        ),
    )
    op.create_index(
        op.f("ix_provider_identities_user_id"),
        "provider_identities",
        ["user_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_provider_identities_user_id"), table_name="provider_identities")
    op.drop_table("provider_identities")
