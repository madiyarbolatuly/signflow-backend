"""memos.deleted_at / deleted_by: удаление записки администратором

Revision ID: 8e26aaef4003
Revises: 3a7c5e1f9b62
Create Date: 2026-12-23 12:00:00

Удаление «мягкое»: записка пропадает из всех перечней, ссылки на подпись
гаснут, но строка, журнал и PDF остаются — это доказательная база, а
ошибочное удаление можно отменить.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "8e26aaef4003"
down_revision: str | None = "3a7c5e1f9b62"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("memos", schema=None) as batch_op:
        batch_op.add_column(sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("deleted_by", sa.String(length=26), nullable=True))
        batch_op.create_foreign_key(
            "fk_memos_deleted_by_users", "users", ["deleted_by"], ["id"]
        )


def downgrade() -> None:
    with op.batch_alter_table("memos", schema=None) as batch_op:
        batch_op.drop_constraint("fk_memos_deleted_by_users", type_="foreignkey")
        batch_op.drop_column("deleted_by")
        batch_op.drop_column("deleted_at")
