from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.conversation import MessageRole
from app.models.user import User
from app.schemas.chat import (
    ChatHistoryCursor,
    ChatMessageResponse,
    ChatRequest,
    ChatResponse,
    PaginatedChatHistoryResponse,
)
from app.services.ai import generate_finance_reply
from app.services.chat_history import (
    get_or_create_conversation,
    get_paginated_user_messages,
    get_recent_messages,
    save_message,
)

router = APIRouter(prefix="/chat", tags=["Jarvis"])


@router.post("/", response_model=ChatResponse)
async def chat(
    data: ChatRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ChatResponse:
    # The authenticated user is the sole key for their permanent conversation.
    conversation = await get_or_create_conversation(db, current_user.id)

    # 2. Fetch the last few turns for context
    history = await get_recent_messages(db, conversation.id, limit=6)

    # 3. Find the most recent transaction ID from previous turns
    last_transaction_id = None
    pending_budget_deletion = None
    for msg in reversed(history):
        if msg.context_metadata and "pending_budget_deletion" in msg.context_metadata:
            pending_budget_deletion = msg.context_metadata["pending_budget_deletion"]
            break
    for msg in reversed(history):
        if msg.context_metadata and "transaction_id" in msg.context_metadata:
            last_transaction_id = msg.context_metadata["transaction_id"]
            break

    # 4. Save the user's incoming message
    await save_message(
        db=db,
        conversation_id=conversation.id,
        role=MessageRole.USER,
        content=data.message,
    )
    history_text = "\n".join(f"{msg.role.capitalize()}: {msg.content}" for msg in history)
    # 5. Generate reply using LLM + history context
    try:
        reply, actions, metadata = await generate_finance_reply(
            db=db,
            user_id=current_user.id,
            message=data.message,
            history_text=history_text,
            last_transaction_id=last_transaction_id,
            pending_budget_deletion=pending_budget_deletion,
            conversation_id=conversation.id,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        print("CHAT ERROR:", repr(exc))  # <--- Useful to see real errors in your terminal!
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    # 6. Save Jarvis's reply along with any metadata (e.g. transaction_id)
    await save_message(
        db=db,
        conversation_id=conversation.id,
        role=MessageRole.ASSISTANT,
        content=reply,
        context_metadata=metadata,
    )

    # Clients do not select or store conversation IDs.
    return ChatResponse(
        reply=reply,
        model="gemini",
        actions=actions,
    )


@router.get("/history", response_model=PaginatedChatHistoryResponse)
async def chat_history(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    limit: int = Query(default=20, ge=1, le=50),
    before_created_at: datetime | None = Query(default=None),
    before_id: int | None = Query(default=None, ge=1),
) -> PaginatedChatHistoryResponse:
    if (before_created_at is None) != (before_id is None):
        raise HTTPException(
            status_code=422,
            detail="before_created_at and before_id must be provided together",
        )
    if before_created_at is not None and before_created_at.tzinfo is not None:
        # Message.created_at is a timezone-naive PostgreSQL timestamp.
        before_created_at = before_created_at.astimezone(timezone.utc).replace(
            tzinfo=None
        )

    messages, has_more = await get_paginated_user_messages(
        db=db,
        user_id=current_user.id,
        limit=limit,
        before_created_at=before_created_at,
        before_id=before_id,
    )
    next_cursor = None
    if has_more and messages:
        oldest_message = messages[0]
        next_cursor = ChatHistoryCursor(
            before_created_at=oldest_message.created_at,
            before_id=oldest_message.id,
        )

    return PaginatedChatHistoryResponse(
        messages=[ChatMessageResponse.model_validate(message) for message in messages],
        has_more=has_more,
        next_cursor=next_cursor,
    )
