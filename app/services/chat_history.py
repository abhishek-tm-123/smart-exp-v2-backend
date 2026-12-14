from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Conversation, Message, MessageRole


async def get_or_create_conversation(db: AsyncSession, user_id: int) -> Conversation:
    """Return the user's permanent conversation, creating it exactly once."""
    statement = (
        insert(Conversation)
        .values(user_id=user_id, title="Chat Session")
        .on_conflict_do_nothing(constraint="uq_conversations_user_id")
        .returning(Conversation.id)
    )
    try:
        await db.execute(statement)
        await db.commit()
    except Exception:
        await db.rollback()
        raise

    result = await db.execute(
        select(Conversation).where(Conversation.user_id == user_id)
    )
    conversation = result.scalar_one_or_none()
    if conversation is None:
        raise RuntimeError("Could not find or create the user's conversation")
    return conversation


async def get_recent_messages(
    db: AsyncSession, conversation_id: int, limit: int = 6
) -> list[Message]:
    """Fetch the latest messages, returned in chronological order."""
    query = (
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(limit)
    )
    result = await db.execute(query)
    messages = list(result.scalars().all())
    messages.reverse()
    return messages


async def get_paginated_user_messages(
    db: AsyncSession,
    user_id: int,
    limit: int,
    before_created_at: datetime | None = None,
    before_id: int | None = None,
) -> tuple[list[Message], bool]:
    """Fetch one newest-first keyset page, returned chronologically."""
    query = (
        select(Message)
        .join(Conversation, Message.conversation_id == Conversation.id)
        .where(Conversation.user_id == user_id)
    )
    if before_created_at is not None and before_id is not None:
        query = query.where(
            or_(
                Message.created_at < before_created_at,
                and_(
                    Message.created_at == before_created_at,
                    Message.id < before_id,
                ),
            )
        )

    query = query.order_by(Message.created_at.desc(), Message.id.desc()).limit(
        limit + 1
    )
    result = await db.execute(query)
    rows = list(result.scalars().all())
    has_more = len(rows) > limit
    messages = rows[:limit]
    messages.reverse()
    return messages, has_more


async def save_message(
    db: AsyncSession,
    conversation_id: int,
    role: MessageRole,
    content: str,
    context_metadata: dict | None = None,
) -> Message:
    """Persist a message and its context metadata."""
    msg = Message(
        conversation_id=conversation_id,
        role=role,
        content=content,
        context_metadata=context_metadata or {},
    )
    db.add(msg)
    await db.commit()
    await db.refresh(msg)
    return msg
