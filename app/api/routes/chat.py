from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.session import get_db
from app.models.conversation import MessageRole
from app.models.user import User
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.ai import generate_finance_reply
from app.services.chat_history import (
    get_or_create_conversation,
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
    # 1. Fetch existing conversation or create a new session
    conversation = await get_or_create_conversation(
        db, current_user.id, data.conversation_id
    )

    # 2. Fetch the last few turns for context
    history = await get_recent_messages(db, conversation.id, limit=6)

    # 3. Find the most recent transaction ID from previous turns
    last_transaction_id = None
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

    # 7. Return reply and conversation_id so client can continue the session
    return ChatResponse(
        reply=reply,
        model="gemini",
        conversation_id=conversation.id,
        actions=actions,
    )