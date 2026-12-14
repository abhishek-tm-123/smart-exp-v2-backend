from datetime import datetime

from pydantic import BaseModel, Field

from app.models.conversation import MessageRole


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)


class ChatResponse(BaseModel):
    reply: str
    model: str
    actions: list[str] = Field(default_factory=list)


class ChatMessageResponse(BaseModel):
    id: int
    role: MessageRole
    content: str | None
    context_metadata: dict
    created_at: datetime

    model_config = {"from_attributes": True}


class ChatHistoryCursor(BaseModel):
    before_created_at: datetime
    before_id: int


class PaginatedChatHistoryResponse(BaseModel):
    messages: list[ChatMessageResponse]
    has_more: bool
    next_cursor: ChatHistoryCursor | None
