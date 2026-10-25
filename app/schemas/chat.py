from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    conversation_id: int | None = None  # <-- ADD THIS


class ChatResponse(BaseModel):
    reply: str
    model: str
    conversation_id: int  # <-- ADD THIS
    actions: list[str] = []
