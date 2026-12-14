"""Add the composite index used by chronological chat history pagination."""

from typing import Sequence, Union

from alembic import op


revision: str = "e9a24c6d81f3"
down_revision: Union[str, Sequence[str], None] = "d8c4a1b7e902"
branch_labels = None
depends_on = None


INDEX_NAME = "ix_messages_conversation_created_at_id"


def upgrade() -> None:
    op.create_index(
        INDEX_NAME,
        "messages",
        ["conversation_id", "created_at", "id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="messages")
