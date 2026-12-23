"""memo_executors: кому отправить согласованный документ на исполнение

Revision ID: c41d7e90b2a5
Revises: 8e26aaef4003
Create Date: 2026-12-23 15:00:00
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "c41d7e90b2a5"
down_revision: str | None = "8e26aaef4003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "memo_executors",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "memo_id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            sa.ForeignKey("memos.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", sa.String(length=26), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=True),
        sa.Column("position", sa.String(length=255), nullable=True),
        sa.UniqueConstraint("memo_id", "email", name="uq_memo_executors_memo_email"),
    )
    op.create_index("ix_memo_executors_email", "memo_executors", ["email"])


def downgrade() -> None:
    op.drop_index("ix_memo_executors_email", table_name="memo_executors")
    op.drop_table("memo_executors")
