"""Clear existing budgets and enforce case-insensitive budget uniqueness.

All existing budget rows are intentionally removed as requested. Downgrading
drops the unique index but cannot restore rows removed during upgrade.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f2c73a91bd04"
down_revision: Union[str, Sequence[str], None] = "e9a24c6d81f3"
branch_labels = None
depends_on = None

INDEX_NAME = "uq_budgets_user_category_period"


def upgrade() -> None:
    # PostgreSQL runs this migration transactionally: if the unique index
    # cannot be created, the budget cleanup is rolled back with it.
    op.execute(sa.text("DELETE FROM budgets"))
    op.execute(
        sa.text(
            f"CREATE UNIQUE INDEX {INDEX_NAME} ON budgets "
            "(user_id, lower(category), period_start, period_end)"
        )
    )


def downgrade() -> None:
    # Budget data intentionally cleared by upgrade is not recoverable here.
    op.drop_index(INDEX_NAME, table_name="budgets")
