"""Merge each user's conversations and enforce one conversation per user.

Messages are moved without changing their IDs or any message fields. The
earliest conversation (created_at, then id) is retained for each user. Users
without a conversation remain without one.

Downgrade removes the uniqueness constraint but does not recreate merged
conversation rows. Restoring the original conversation grouping requires a
database backup taken before upgrade; the migration intentionally avoids
keeping a permanent copy of duplicate conversation records.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d8c4a1b7e902"
down_revision: Union[str, Sequence[str], None] = "ec2b79bfeb0d"
branch_labels = None
depends_on = None


CONSTRAINT_NAME = "uq_conversations_user_id"


def upgrade() -> None:
    bind = op.get_bind()
    # Block concurrent writes while the merge and unique constraint are
    # applied, so a chat request cannot create or populate a duplicate row.
    bind.execute(
        sa.text("LOCK TABLE conversations, messages IN ACCESS EXCLUSIVE MODE")
    )
    message_count_before = bind.execute(
        sa.text("SELECT count(*) FROM messages")
    ).scalar_one()

    canonical = """
        SELECT DISTINCT ON (user_id) user_id, id
        FROM conversations
        ORDER BY user_id, created_at, id
    """

    # Reassign first so the duplicate conversation deletion cannot cascade to
    # any message. All message columns other than conversation_id are intact.
    bind.execute(
        sa.text(
            f"""
            WITH canonical AS ({canonical})
            UPDATE messages AS message
            SET conversation_id = canonical.id
            FROM conversations AS old_conversation
            JOIN canonical
              ON canonical.user_id = old_conversation.user_id
            WHERE message.conversation_id = old_conversation.id
              AND old_conversation.id <> canonical.id
            """
        )
    )

    remaining_duplicate_messages = bind.execute(
        sa.text(
            f"""
            WITH canonical AS ({canonical})
            SELECT count(*)
            FROM messages AS message
            JOIN conversations AS conversation
              ON conversation.id = message.conversation_id
            JOIN canonical
              ON canonical.user_id = conversation.user_id
            WHERE conversation.id <> canonical.id
            """
        )
    ).scalar_one()
    if remaining_duplicate_messages:
        raise RuntimeError(
            "Conversation merge stopped: messages remain on duplicate conversations"
        )

    bind.execute(
        sa.text(
            f"""
            WITH canonical AS ({canonical})
            DELETE FROM conversations AS duplicate
            USING canonical
            WHERE duplicate.user_id = canonical.user_id
              AND duplicate.id <> canonical.id
            """
        )
    )

    message_count_after = bind.execute(
        sa.text("SELECT count(*) FROM messages")
    ).scalar_one()
    if message_count_after != message_count_before:
        raise RuntimeError(
            "Conversation merge stopped: the message count changed"
        )

    op.create_unique_constraint(
        CONSTRAINT_NAME, "conversations", ["user_id"]
    )


def downgrade() -> None:
    """Remove the uniqueness rule; restore conversation splits from backup."""
    op.drop_constraint(CONSTRAINT_NAME, "conversations", type_="unique")
