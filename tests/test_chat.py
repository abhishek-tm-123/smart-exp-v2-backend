from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy.dialects import postgresql

from app.api.deps import get_current_user
from app.api.routes import chat as chat_routes
from app.db.session import get_db
from app.main import app
from app.models.conversation import MessageRole
from app.schemas.chat import ChatRequest
from app.services.chat_history import (
    get_or_create_conversation,
    get_paginated_user_messages,
    get_recent_messages,
)


class _ScalarResult:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class _MessagesResult:
    def __init__(self, values):
        self.values = values

    def scalars(self):
        return self

    def all(self):
        return self.values


class _ConversationSession:
    def __init__(self, conversation):
        self.conversation = conversation
        self.statements = []
        self.commits = 0

    async def execute(self, statement):
        self.statements.append(statement)
        if len(self.statements) == 1:
            return _ScalarResult(None)
        return _ScalarResult(self.conversation)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        raise AssertionError("unexpected rollback")


class _PagedSession:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.statements = []

    async def execute(self, statement):
        self.statements.append(statement)
        return _MessagesResult(next(self.pages))


def _message(message_id: int, created_at: datetime):
    return SimpleNamespace(
        id=message_id,
        role=MessageRole.USER if message_id % 2 else MessageRole.ASSISTANT,
        content=f"message {message_id}",
        context_metadata={"message_id": message_id},
        created_at=created_at,
    )


def _older_rows(messages, created_at, message_id):
    boundary = (created_at, message_id)
    eligible = [
        message
        for message in messages
        if (message.created_at, message.id) < boundary
    ]
    return sorted(eligible, key=lambda message: (message.created_at, message.id), reverse=True)


@pytest.mark.anyio
async def test_get_or_create_uses_unique_constraint_for_race_safety():
    conversation = SimpleNamespace(id=42, user_id=7)
    db = _ConversationSession(conversation)

    result = await get_or_create_conversation(db, user_id=7)

    insert_sql = str(db.statements[0].compile(dialect=postgresql.dialect()))
    assert "ON CONFLICT ON CONSTRAINT uq_conversations_user_id DO NOTHING" in insert_sql
    assert result is conversation
    assert db.commits == 1


@pytest.mark.anyio
async def test_recent_messages_are_returned_chronologically():
    newest_first = [_message(i, datetime(2026, 1, 1)) for i in (3, 2, 1)]
    db = SimpleNamespace(execute=AsyncMock(return_value=_MessagesResult(newest_first)))

    result = await get_recent_messages(db, conversation_id=42, limit=3)

    assert [message.id for message in result] == [1, 2, 3]


@pytest.mark.anyio
async def test_initial_page_returns_latest_twenty_in_chronological_order():
    start = datetime(2026, 1, 1)
    all_messages = [_message(i, start + timedelta(minutes=i)) for i in range(1, 46)]
    first_query_rows = list(reversed(all_messages[-21:]))
    db = _PagedSession([first_query_rows])

    messages, has_more = await get_paginated_user_messages(db, 7, limit=20)

    assert [message.id for message in messages] == list(range(26, 46))
    assert has_more is True
    compiled = db.statements[0].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "ORDER BY messages.created_at DESC, messages.id DESC" in sql
    assert 21 in compiled.params.values()
    assert "conversations.user_id" in sql
    assert 7 in db.statements[0].compile(dialect=postgresql.dialect()).params.values()


@pytest.mark.anyio
async def test_older_pages_use_composite_cursor_without_gaps_or_duplicates():
    start = datetime(2026, 1, 1)
    # Groups of three share a timestamp to exercise the ID tie-breaker.
    all_messages = [
        _message(i, start + timedelta(minutes=i // 3)) for i in range(1, 46)
    ]
    page1_rows = list(reversed(all_messages[-21:]))
    page1, has_more1 = await get_paginated_user_messages(
        _PagedSession([page1_rows]), 7, limit=20
    )
    cursor1 = page1[0]

    page2_rows = _older_rows(all_messages, cursor1.created_at, cursor1.id)[:21]
    page2, has_more2 = await get_paginated_user_messages(
        _PagedSession([page2_rows]),
        7,
        limit=20,
        before_created_at=cursor1.created_at,
        before_id=cursor1.id,
    )
    cursor2 = page2[0]

    page3_rows = _older_rows(all_messages, cursor2.created_at, cursor2.id)[:21]
    page3, has_more3 = await get_paginated_user_messages(
        _PagedSession([page3_rows]),
        7,
        limit=20,
        before_created_at=cursor2.created_at,
        before_id=cursor2.id,
    )

    pages = [page3, page2, page1]
    combined = [message.id for page in pages for message in page]
    assert has_more1 is True
    assert has_more2 is True
    assert has_more3 is False
    assert combined == list(range(1, 46))
    assert len(combined) == len(set(combined))
    assert (page1[0].created_at, page1[0].id) == (cursor1.created_at, cursor1.id)
    assert (page2[0].created_at, page2[0].id) == (cursor2.created_at, cursor2.id)

    # Verify the actual cursor comparison shape independently from the fake rows.
    query_session = _PagedSession([page2_rows])
    await get_paginated_user_messages(
        query_session,
        7,
        limit=20,
        before_created_at=cursor1.created_at,
        before_id=cursor1.id,
    )
    cursor_sql = str(query_session.statements[0].compile(dialect=postgresql.dialect()))
    assert "messages.created_at <" in cursor_sql
    assert "messages.created_at =" in cursor_sql
    assert "messages.id <" in cursor_sql


@pytest.mark.anyio
async def test_cursor_page_tie_uses_id_to_break_equal_timestamps():
    timestamp = datetime(2026, 1, 1, 12, 0)
    rows = [_message(i, timestamp) for i in (10, 9, 8)]
    db = _PagedSession([rows])

    messages, has_more = await get_paginated_user_messages(
        db,
        user_id=7,
        limit=2,
        before_created_at=timestamp,
        before_id=11,
    )

    assert [message.id for message in messages] == [9, 10]
    assert has_more is True
    sql = str(db.statements[0].compile(dialect=postgresql.dialect()))
    assert "messages.id <" in sql


async def _install_route_overrides(monkeypatch, user_id=7):
    async def fake_db():
        yield object()

    async def fake_user():
        return SimpleNamespace(id=user_id)

    monkeypatch.setitem(app.dependency_overrides, get_db, fake_db)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, fake_user)


@pytest.mark.anyio
async def test_history_endpoint_returns_paginated_response_and_oldest_cursor(
    client: AsyncClient, monkeypatch
):
    await _install_route_overrides(monkeypatch)
    start = datetime(2026, 1, 1)
    messages = [_message(i, start + timedelta(minutes=i)) for i in range(1, 3)]
    lookup = AsyncMock(return_value=(messages, True))
    monkeypatch.setattr(chat_routes, "get_paginated_user_messages", lookup)

    response = await client.get("/chat/history?limit=2")

    assert response.status_code == 200
    data = response.json()
    assert [item["id"] for item in data["messages"]] == [1, 2]
    assert data["has_more"] is True
    assert data["next_cursor"] == {
        "before_created_at": messages[0].created_at.isoformat(),
        "before_id": messages[0].id,
    }
    assert lookup.await_args.kwargs["user_id"] == 7


@pytest.mark.anyio
async def test_history_endpoint_passes_composite_cursor(client: AsyncClient, monkeypatch):
    await _install_route_overrides(monkeypatch)
    lookup = AsyncMock(return_value=([], False))
    monkeypatch.setattr(chat_routes, "get_paginated_user_messages", lookup)
    timestamp = "2026-01-01T12:30:00"

    response = await client.get(
        f"/chat/history?before_created_at={timestamp}&before_id=42"
    )

    assert response.status_code == 200
    assert lookup.await_args.kwargs["before_created_at"] == datetime.fromisoformat(timestamp)
    assert lookup.await_args.kwargs["before_id"] == 42


@pytest.mark.anyio
async def test_history_normalizes_timezone_aware_cursor_for_naive_database_timestamp(
    client: AsyncClient, monkeypatch
):
    await _install_route_overrides(monkeypatch)
    lookup = AsyncMock(return_value=([], False))
    monkeypatch.setattr(chat_routes, "get_paginated_user_messages", lookup)

    response = await client.get(
        "/chat/history?before_created_at=2026-01-01T12%3A30%3A00%2B04%3A00&before_id=42"
    )

    assert response.status_code == 200
    assert lookup.await_args.kwargs["before_created_at"] == datetime(2026, 1, 1, 8, 30)


@pytest.mark.anyio
async def test_empty_history_has_no_cursor_and_does_not_create_conversation(
    client: AsyncClient, monkeypatch
):
    await _install_route_overrides(monkeypatch, user_id=8)
    lookup = AsyncMock(return_value=([], False))
    create = AsyncMock()
    monkeypatch.setattr(chat_routes, "get_paginated_user_messages", lookup)
    monkeypatch.setattr(chat_routes, "get_or_create_conversation", create)

    response = await client.get("/chat/history")

    assert response.status_code == 200
    assert response.json() == {"messages": [], "has_more": False, "next_cursor": None}
    assert lookup.await_args.kwargs["user_id"] == 8
    create.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("query", ["limit=0", "limit=51"])
async def test_history_rejects_invalid_limits(client: AsyncClient, monkeypatch, query):
    await _install_route_overrides(monkeypatch)
    response = await client.get(f"/chat/history?{query}")
    assert response.status_code == 422


@pytest.mark.anyio
@pytest.mark.parametrize(
    "query",
    [
        "before_id=10",
        "before_created_at=2026-01-01T00%3A00%3A00",
    ],
)
async def test_history_rejects_incomplete_cursor(client: AsyncClient, monkeypatch, query):
    await _install_route_overrides(monkeypatch)
    response = await client.get(f"/chat/history?{query}")
    assert response.status_code == 422


@pytest.mark.anyio
async def test_chat_reuses_user_conversation_and_keeps_transaction_context(monkeypatch):
    conversation = SimpleNamespace(id=42)
    recent = [
        SimpleNamespace(
            role=MessageRole.ASSISTANT,
            content="Added it.",
            context_metadata={"transaction_id": 9001},
        )
    ]
    get_conversation = AsyncMock(return_value=conversation)
    get_recent = AsyncMock(return_value=recent)
    save = AsyncMock()
    generate = AsyncMock(return_value=("Done.", ["add_expense"], {}))
    monkeypatch.setattr(chat_routes, "get_or_create_conversation", get_conversation)
    monkeypatch.setattr(chat_routes, "get_recent_messages", get_recent)
    monkeypatch.setattr(chat_routes, "save_message", save)
    monkeypatch.setattr(chat_routes, "generate_finance_reply", generate)

    response = await chat_routes.chat(
        data=ChatRequest(message="change that expense"),
        db=object(),
        current_user=SimpleNamespace(id=7),
    )

    assert get_conversation.await_args.args[1] == 7
    assert get_recent.await_args.args[1:] == (42,)
    assert generate.await_args.kwargs["last_transaction_id"] == 9001
    assert save.await_count == 2
    assert response.reply == "Done."
    assert "conversation_id" not in response.model_dump()


@pytest.mark.anyio
async def test_chat_passes_latest_pending_budget_confirmation(monkeypatch):
    pending = {
        "budget_id": 12,
        "user_id": 7,
        "category": "Food",
        "period_start": "2026-12-01",
        "period_end": "2026-12-31",
    }
    history = [
        SimpleNamespace(role=MessageRole.ASSISTANT, content="Confirm?", context_metadata={
            "pending_budget_deletion": pending,
        })
    ]
    monkeypatch.setattr(
        chat_routes,
        "get_or_create_conversation",
        AsyncMock(return_value=SimpleNamespace(id=42)),
    )
    monkeypatch.setattr(chat_routes, "get_recent_messages", AsyncMock(return_value=history))
    monkeypatch.setattr(chat_routes, "save_message", AsyncMock())
    generate = AsyncMock(return_value=("Deleted.", ["delete_budget"], {
        "pending_budget_deletion": None,
    }))
    monkeypatch.setattr(chat_routes, "generate_finance_reply", generate)

    await chat_routes.chat(
        data=ChatRequest(message="yes"),
        db=object(),
        current_user=SimpleNamespace(id=7),
    )

    assert generate.await_args.kwargs["pending_budget_deletion"] == pending
