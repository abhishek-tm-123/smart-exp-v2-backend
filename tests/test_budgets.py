from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.schemas.budgets import BudgetCreate, BudgetUpdate
from app.services import ai, finance


class _Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def scalar_one(self):
        return self.value

    def scalars(self):
        return self

    def all(self):
        return self.value


def _budget(budget_id=12, user_id=7, category="Food"):
    return SimpleNamespace(
        id=budget_id,
        user_id=user_id,
        category=category,
        amount=Decimal("500.00"),
        period_start=date(2026, 12, 1),
        period_end=date(2026, 12, 31),
    )


@pytest.mark.anyio
async def test_create_budget_uses_case_insensitive_postgres_upsert():
    created = _budget()
    db = SimpleNamespace(
        execute=AsyncMock(side_effect=[_Result(None), _Result(created)]),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )
    data = BudgetCreate(
        category="Food",
        amount="500.00",
        period_start="2026-12-01",
        period_end="2026-12-31",
    )

    result = await finance.create_budget(db, 7, data)

    assert result.user_id == 7
    statement = db.execute.await_args_list[0].args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    assert "ON CONFLICT (user_id, lower(category), period_start, period_end) DO UPDATE" in str(compiled)
    assert "amount = excluded.amount" in str(compiled)
    db.commit.assert_awaited_once()
    db.refresh.assert_awaited_once_with(result)


@pytest.mark.anyio
async def test_update_budget_filters_by_budget_and_user_and_updates_amount():
    budget = _budget()
    db = SimpleNamespace(
        execute=AsyncMock(return_value=_Result(budget)),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )

    result = await finance.update_budget(db, 7, 12, BudgetUpdate(amount="750.00"))

    statement = db.execute.await_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    assert "budgets.id" in str(compiled)
    assert "budgets.user_id" in str(compiled)
    assert 7 in compiled.params.values()
    assert 12 in compiled.params.values()
    assert result.amount == Decimal("750.00")
    db.commit.assert_awaited_once()


@pytest.mark.anyio
async def test_update_budget_returns_none_for_missing_or_unowned_budget():
    db = SimpleNamespace(
        execute=AsyncMock(return_value=_Result(None)),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )

    result = await finance.update_budget(db, 7, 900, BudgetUpdate(amount="750.00"))

    assert result is None
    db.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_delete_budget_deletes_only_the_owned_budget_row():
    budget = _budget()
    db = SimpleNamespace(
        execute=AsyncMock(return_value=_Result(budget)),
        delete=AsyncMock(),
        commit=AsyncMock(),
    )

    deleted = await finance.delete_budget(db, 7, 12)

    compiled = db.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "budgets.user_id" in str(compiled)
    assert 7 in compiled.params.values()
    db.delete.assert_awaited_once_with(budget)
    db.commit.assert_awaited_once()
    assert deleted is True


@pytest.mark.anyio
async def test_delete_budget_does_not_delete_when_missing_or_not_owned():
    db = SimpleNamespace(
        execute=AsyncMock(return_value=_Result(None)),
        delete=AsyncMock(),
        commit=AsyncMock(),
    )

    deleted = await finance.delete_budget(db, 7, 99)

    assert deleted is False
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_delete_budget_rejects_stale_confirmation_snapshot():
    changed_budget = _budget()
    changed_budget.amount = Decimal("600.00")
    db = SimpleNamespace(
        execute=AsyncMock(return_value=_Result(changed_budget)),
        delete=AsyncMock(),
        commit=AsyncMock(),
    )

    deleted = await finance.delete_budget(
        db,
        7,
        12,
        expected_budget={
            "category": "Food",
            "amount": "500.00",
            "period_start": "2026-12-01",
            "period_end": "2026-12-31",
        },
    )

    assert deleted is False
    db.delete.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.anyio
async def test_find_user_budgets_filters_by_owner_category_and_period():
    budget = _budget()
    db = SimpleNamespace(execute=AsyncMock(return_value=_Result([budget])))

    matches = await finance.find_user_budgets(
        db, 7, "food", period_start=date(2026, 12, 1)
    )

    compiled = db.execute.await_args.args[0].compile(dialect=postgresql.dialect())
    assert "budgets.user_id" in str(compiled)
    assert "lower(budgets.category)" in str(compiled)
    assert "budgets.period_start" in str(compiled)
    assert 7 in compiled.params.values()
    assert "food" in compiled.params.values()
    assert matches == [budget]


@pytest.mark.anyio
async def test_budget_status_sums_owned_expenses_for_case_insensitive_category_and_period():
    budget = _budget(category="food")
    budget.amount = Decimal("4000.00")
    db = SimpleNamespace(execute=AsyncMock(return_value=_Result(Decimal("48.00"))))

    status = await finance.budget_status(db, 7, budget)

    statement = db.execute.await_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "sum(transactions.amount)" in sql.lower()
    assert "lower(transactions.category)" in sql.lower()
    assert "transactions.transaction_type" in sql
    assert "transactions.user_id" in sql
    assert "transactions.transaction_date >=" in sql
    assert "transactions.transaction_date <=" in sql
    assert 7 in compiled.params.values()
    assert "expense" in compiled.params.values()
    assert "food" in compiled.params.values()
    assert budget.period_start in compiled.params.values()
    assert budget.period_end in compiled.params.values()
    assert status["spent"] == Decimal("48.00")
    assert status["remaining"] == Decimal("3952.00")
    assert status["percentage_used"] == Decimal("1.2")


@pytest.mark.anyio
async def test_budget_status_handles_zero_amount_without_division_error():
    budget = _budget()
    budget.amount = Decimal("0.00")
    db = SimpleNamespace(execute=AsyncMock(return_value=_Result(Decimal("0.00"))))

    status = await finance.budget_status(db, 7, budget)

    assert status["spent"] == Decimal("0.00")
    assert status["remaining"] == Decimal("0.00")
    assert status["percentage_used"] == Decimal("0")


def test_budget_update_rejects_zero_or_negative_amounts():
    for amount in ("0", "-1"):
        with pytest.raises(ValidationError):
            BudgetUpdate(amount=amount)


@pytest.mark.anyio
async def test_update_tool_does_not_mutate_for_invalid_amount(monkeypatch):
    monkeypatch.setattr(ai, "find_user_budgets", AsyncMock(return_value=[_budget()]))
    update = AsyncMock()
    monkeypatch.setattr(ai, "update_budget", update)

    result = await ai._run_tool(
        object(), 7, "update_budget", {"category": "Food", "amount": 0}
    )

    assert "error" in result
    update.assert_not_awaited()


@pytest.mark.anyio
async def test_update_tool_updates_unique_category_match(monkeypatch):
    match = _budget()
    updated = _budget()
    updated.amount = Decimal("900.00")
    find = AsyncMock(return_value=[match])
    update = AsyncMock(return_value=updated)
    monkeypatch.setattr(ai, "find_user_budgets", find)
    monkeypatch.setattr(ai, "update_budget", update)

    result = await ai._run_tool(
        object(),
        7,
        "update_budget",
        {"category": "Food", "amount": 900},
    )

    assert result["status"] == "updated"
    assert result["budget"]["amount"] == "900.00"
    assert find.await_args.args[1:3] == (7, "Food")
    assert update.await_args.args[1:3] == (7, match.id)
    assert update.await_args.args[3].amount == Decimal("900")


@pytest.mark.anyio
async def test_ambiguous_budget_match_requests_clarification_without_mutation(monkeypatch):
    matches = [_budget(12), _budget(13)]
    find = AsyncMock(return_value=matches)
    update = AsyncMock()
    monkeypatch.setattr(ai, "find_user_budgets", find)
    monkeypatch.setattr(ai, "update_budget", update)

    result = await ai._run_tool(
        object(),
        7,
        "update_budget",
        {"category": "Food", "amount": 900},
    )

    assert result["status"] == "ambiguous"
    assert len(result["budgets"]) == 2
    update.assert_not_awaited()


@pytest.mark.anyio
async def test_delete_tool_only_requests_confirmation(monkeypatch):
    match = _budget()
    monkeypatch.setattr(ai, "find_user_budgets", AsyncMock(return_value=[match]))
    delete = AsyncMock()
    monkeypatch.setattr(ai, "delete_budget", delete)

    result = await ai._run_tool(
        object(), 7, "delete_budget", {"category": "Food"}, conversation_id=88
    )

    assert result["status"] == "confirmation_required"
    assert result["pending_budget_deletion"]["budget_id"] == match.id
    assert result["pending_budget_deletion"]["user_id"] == 7
    assert result["pending_budget_deletion"]["conversation_id"] == 88
    delete.assert_not_awaited()


@pytest.mark.anyio
async def test_gemini_budget_tool_schemas_are_strict(monkeypatch):
    from google import genai

    class _Models:
        async def generate_content(self, **kwargs):
            self.config = kwargs["config"]
            return SimpleNamespace(function_calls=[], text="Ready.")

    models = _Models()
    fake_client = SimpleNamespace(aio=SimpleNamespace(models=models))
    monkeypatch.setattr(ai.settings, "GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(genai, "Client", lambda api_key: fake_client)

    await ai.generate_finance_reply(object(), 7, "How are my budgets?")

    serialized_tools = [tool.to_json_dict() for tool in models.config.tools]
    declarations = serialized_tools[0]["function_declarations"]
    names = [declaration["name"] for declaration in declarations]
    assert names[7:9] == ["update_budget", "delete_budget"]
    assert {"set_budget", "get_budget_status", "update_budget", "delete_budget"} <= set(names)

    def find_unsupported_fields(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {"additional_properties", "additionalProperties"}:
                    return [key]
                found = find_unsupported_fields(child)
                if found:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = find_unsupported_fields(child)
                if found:
                    return found
        return []

    assert find_unsupported_fields(serialized_tools) == []
    update_parameters = declarations[7]["parameters"]
    delete_parameters = declarations[8]["parameters"]
    assert set(update_parameters["properties"]) == {
        "category", "amount", "period_start", "period_end"
    }
    assert update_parameters["required"] == ["category", "amount"]
    assert set(delete_parameters["properties"]) == {
        "category", "period_start", "period_end"
    }
    assert delete_parameters["required"] == ["category"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("update_budget", {"category": "Food", "amount": 900, "budget_id": 12}),
        ("delete_budget", {"category": "Food", "force": True}),
    ],
)
async def test_budget_tools_reject_unexpected_arguments(
    monkeypatch, tool_name, arguments
):
    find = AsyncMock()
    update = AsyncMock()
    delete = AsyncMock()
    monkeypatch.setattr(ai, "find_user_budgets", find)
    monkeypatch.setattr(ai, "update_budget", update)
    monkeypatch.setattr(ai, "delete_budget", delete)

    result = await ai._run_tool(object(), 7, tool_name, arguments)

    assert "error" in result
    find.assert_not_awaited()
    update.assert_not_awaited()
    delete.assert_not_awaited()


@pytest.mark.anyio
async def test_delete_confirmation_deletes_exact_pending_budget(monkeypatch):
    pending = {
        "budget_id": 12,
        "user_id": 7,
        "conversation_id": 55,
        "category": "Food",
        "period_start": "2026-12-01",
        "period_end": "2026-12-31",
    }
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(ai, "delete_budget", delete)

    reply, actions, metadata = await ai.generate_finance_reply(
        object(), 7, "Yes, delete it", pending_budget_deletion=pending,
        conversation_id=55,
    )

    assert delete.await_args.args[1:] == (7, 12)
    assert actions == ["delete_budget"]
    assert "Deleted the Food budget" in reply
    assert metadata["pending_budget_deletion"] is None


@pytest.mark.anyio
async def test_delete_confirmation_is_user_bound_and_cancellable(monkeypatch):
    pending = {"budget_id": 12, "user_id": 7, "conversation_id": 55, "category": "Food"}
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(ai, "delete_budget", delete)

    unauthorized = await ai.generate_finance_reply(
        object(), 8, "yes", pending_budget_deletion=pending, conversation_id=55
    )
    cancelled = await ai.generate_finance_reply(
        object(), 7, "no", pending_budget_deletion=pending, conversation_id=55
    )

    delete.assert_not_awaited()
    assert unauthorized[2]["pending_budget_deletion"] is None
    assert "No budget was deleted" in unauthorized[0]
    assert "Nothing was deleted" in cancelled[0]


@pytest.mark.anyio
async def test_delete_confirmation_is_conversation_bound(monkeypatch):
    pending = {"budget_id": 12, "user_id": 7, "conversation_id": 55, "category": "Food"}
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(ai, "delete_budget", delete)

    result = await ai.generate_finance_reply(
        object(), 7, "yes", pending_budget_deletion=pending, conversation_id=56
    )

    delete.assert_not_awaited()
    assert result[2]["pending_budget_deletion"] is None
    assert "No budget was deleted" in result[0]
