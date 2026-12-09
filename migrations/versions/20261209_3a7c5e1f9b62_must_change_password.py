"""users.must_change_password: смена выданного пароля при первом входе

Revision ID: 3a7c5e1f9b62
Revises: 8f2d4c6a1e37
Create Date: 2026-12-09 12:00:00

Пароли, выданные до этой миграции, разошлись CSV-файлами — их видел не
только владелец. Поэтому всем, у кого пароль уже есть, при следующем входе
предлагается задать свой.
"""

from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "3a7c5e1f9b62"
down_revision: str | None = "8f2d4c6a1e37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "must_change_password",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )

    users = sa.table(
        "users",
        sa.column("password_hash", sa.String),
        sa.column("must_change_password", sa.Boolean),
    )
    op.execute(
        users.update()
        .where(users.c.password_hash.isnot(None))
        .values(must_change_password=True)
    )


def downgrade() -> None:
    with op.batch_alter_table("users", schema=None) as batch_op:
        batch_op.drop_column("must_change_password")
