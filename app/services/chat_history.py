from sqlalchemy.ext.asyncio import AsyncSession
from typing import Optional
from app.models.conversation import Conversation,Message,MessageRole
from sqlalchemy import select

async def get_or_create_conversation(
    db:AsyncSession,
    user_id:int,
    conversation_id:Optional[int] = None,
)-> Conversation:
    """find an existing conversation belonging to the user or creates a new one"""
    if conversation_id:
        result= await db.execute(
            select(Conversation).where(Conversation.id == conversation_id,
                                       Conversation.user_id == user_id)
        )
        conversations = result.scalar_one_or_none()
        if conversations:
            return conversations
        
    """creating new conversation if not fount or none provided"""
    
    conversation = Conversation(user_id=user_id,title="Chat Session")
    db.add(conversation)
    await db.commit()
    await db.refresh(conversation)
    return conversation

async def get_recent_messages(
    db: AsyncSession, conversation_id: int, limit: int = 6
) -> list[Message]:
    """Fetches the last N messages in chronological order (oldest to newest)."""
    # 1. Fetch latest messages (descending order to get the newest N)
    query = (
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(limit)
    )
    result = await db.execute(query)
    messages = list(result.scalars().all())
    # 2. Reverse so they read chronologically for the LLM prompt
    messages.reverse()
    return messages
    
async def save_message(
    db: AsyncSession,
    conversation_id: int,
    role: MessageRole,
    content: str,
    context_metadata: Optional[dict] = None
) -> Message:
    """Saves a message turn and updates the conversation timestamp."""
    msg = Message(
        conversation_id=conversation_id,
        role=role,
        content=content,
        context_metadata=context_metadata or {}
    )
    db.add(msg)
    await db.commit()
    await db.refresh(msg)
    return msg