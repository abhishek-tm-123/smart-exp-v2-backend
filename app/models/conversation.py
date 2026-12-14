from datetime import datetime
from app.db.base import Base
from sqlalchemy import ForeignKey, Text, String, DateTime, UniqueConstraint, func
from sqlalchemy.orm import Mapped,mapped_column,relationship
from sqlalchemy import Enum as SQLAlchemyEnum
from sqlalchemy.dialects.postgresql import JSONB
from enum import Enum

class MessageRole(str, Enum):
    USER = "user"
    ASSISTANT = "assistant"
    
class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (UniqueConstraint("user_id", name="uq_conversations_user_id"),)
    
    id: Mapped[int] = mapped_column(primary_key=True,index=True)
    
    user_id : Mapped[int] = mapped_column(
        ForeignKey("users.id",ondelete="CASCADE"),index=True,nullable=False
    )
    
    title : Mapped[str] = mapped_column(String(200),nullable=False)
    
    created_at : Mapped[datetime] = mapped_column(
        DateTime,server_default=func.now(),nullable=False
    )
    
    updated_at : Mapped[datetime] = mapped_column(
        DateTime,onupdate=func.now(),nullable=False,server_default=func.now()
    )
    
    user = relationship("User", back_populates="conversation")
    messages = relationship(
        "Message",
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="Message.created_at, Message.id",
    )
    
    
class Message(Base):
    __tablename__ = "messages"
    
    id: Mapped[int] = mapped_column(primary_key=True,index=True)
    
    conversation_id : Mapped[int] = mapped_column(
        ForeignKey("conversations.id",ondelete="CASCADE"),index=True,nullable=False
        
    )
    
    role : Mapped[MessageRole] = mapped_column(
        SQLAlchemyEnum(
            MessageRole,
            name="message_role",
            native_enum=False,
            create_constraint=True,
        ),
        nullable=False
        
    )
    
    content : Mapped[str | None] = mapped_column(Text,nullable=True)
    
    context_metadata: Mapped[dict] = mapped_column(
        JSONB,
        default=dict,
        nullable=False
    )
    
    created_at : Mapped[datetime] = mapped_column(
        DateTime,server_default=func.now(),nullable=False
    )
    
    conversation = relationship("Conversation",back_populates="messages")
