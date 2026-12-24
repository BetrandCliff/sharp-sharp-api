"""add business plans and company user associations

Revision ID: e4c1a9b7d203
Revises: d9f4b72a6c10
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e4c1a9b7d203"
down_revision: Union[str, None] = "d9f4b72a6c10"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "companies",
        sa.Column(
            "plan",
            sa.String(length=40),
            server_default="free",
            nullable=False,
        ),
    )
    op.add_column(
        "users",
        sa.Column("company_id", sa.UUID(as_uuid=False), nullable=True),
    )
    op.create_index(
        op.f("ix_users_company_id"),
        "users",
        ["company_id"],
        unique=False,
    )
    op.create_foreign_key(
        "fk_users_company_id_companies",
        "users",
        "companies",
        ["company_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.execute(
        "UPDATE users SET company_id = companies.id, role = 'company' "
        "FROM companies WHERE users.id = companies.auth_id"
    )


def downgrade() -> None:
    op.drop_constraint("fk_users_company_id_companies", "users", type_="foreignkey")
    op.drop_index(op.f("ix_users_company_id"), table_name="users")
    op.drop_column("users", "company_id")
    op.drop_column("companies", "plan")
