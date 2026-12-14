from datetime import date
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.budget import Budget
from app.models.transaction import Transaction
from app.schemas.budgets import BudgetCreate, BudgetUpdate
from app.schemas.summary import CategorySummary, SpendingSummary


async def spending_summary(db: AsyncSession, user_id: int, from_date: date, to_date: date) -> SpendingSummary:
    base = [Transaction.user_id == user_id, Transaction.transaction_date >= from_date, Transaction.transaction_date <= to_date]
    totals = await db.execute(
        select(Transaction.transaction_type, func.coalesce(func.sum(Transaction.amount), 0)).where(*base).group_by(Transaction.transaction_type)
    )
    amounts = {kind: Decimal(str(total)) for kind, total in totals.all()}
    categories = await db.execute(
        select(Transaction.category, func.coalesce(func.sum(Transaction.amount), 0)).where(*base, Transaction.transaction_type == "expense").group_by(Transaction.category).order_by(func.sum(Transaction.amount).desc())
    )
    expenses = amounts.get("expense", Decimal("0"))
    income = amounts.get("income", Decimal("0"))
    return SpendingSummary(
        from_date=from_date,
        to_date=to_date,
        total_expenses=expenses,
        total_income=income,
        net=income - expenses,
        by_category=[CategorySummary(category=category, total=Decimal(str(total))) for category, total in categories.all()],
    )


async def create_budget(db: AsyncSession, user_id: int, data: BudgetCreate) -> Budget:
    """Create or replace the amount for the user's category and date range."""
    values = data.model_dump()
    statement = pg_insert(Budget).values(user_id=user_id, **values)
    statement = statement.on_conflict_do_update(
        index_elements=[
            Budget.user_id,
            func.lower(Budget.category),
            Budget.period_start,
            Budget.period_end,
        ],
        set_={"amount": statement.excluded.amount},
    )
    await db.execute(statement)
    await db.commit()
    result = await db.execute(
        select(Budget).where(
            Budget.user_id == user_id,
            func.lower(Budget.category) == values["category"].lower(),
            Budget.period_start == values["period_start"],
            Budget.period_end == values["period_end"],
        )
    )
    budget = result.scalar_one()
    await db.refresh(budget)
    return budget


async def find_user_budgets(
    db: AsyncSession,
    user_id: int,
    category: str,
    period_start: date | None = None,
    period_end: date | None = None,
) -> list[Budget]:
    """Find this user's budgets matching a category and any supplied period."""
    query = select(Budget).where(
        Budget.user_id == user_id,
        func.lower(Budget.category) == category.strip().lower(),
    )
    if period_start is not None:
        query = query.where(Budget.period_start == period_start)
    if period_end is not None:
        query = query.where(Budget.period_end == period_end)
    query = query.order_by(Budget.period_start, Budget.period_end, Budget.id)
    result = await db.execute(query)
    return list(result.scalars().all())


async def update_budget(
    db: AsyncSession,
    user_id: int,
    budget_id: int,
    data: BudgetUpdate,
) -> Budget | None:
    """Update a budget only when it belongs to the authenticated user."""
    result = await db.execute(
        select(Budget).where(Budget.id == budget_id, Budget.user_id == user_id)
    )
    budget = result.scalar_one_or_none()
    if budget is None:
        return None

    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(budget, field, value)
    await db.commit()
    await db.refresh(budget)
    return budget


async def delete_budget(
    db: AsyncSession,
    user_id: int,
    budget_id: int,
    expected_budget: dict | None = None,
) -> bool:
    """Delete only an owned budget row; transactions are not related to it."""
    query = select(Budget).where(Budget.id == budget_id, Budget.user_id == user_id)
    if expected_budget is not None:
        query = query.with_for_update()
    result = await db.execute(query)
    budget = result.scalar_one_or_none()
    if budget is None:
        return False
    if expected_budget is not None:
        try:
            matches_confirmation = (
                expected_budget.get("category") == budget.category
                and Decimal(str(expected_budget["amount"])) == budget.amount
                and date.fromisoformat(expected_budget["period_start"])
                == budget.period_start
                and date.fromisoformat(expected_budget["period_end"])
                == budget.period_end
            )
        except (KeyError, TypeError, ValueError):
            matches_confirmation = False
        if not matches_confirmation:
            return False
    await db.delete(budget)
    await db.commit()
    return True


async def budget_status(db: AsyncSession, user_id: int, budget: Budget) -> dict:
    result = await db.execute(
        select(func.coalesce(func.sum(Transaction.amount), 0)).where(
            Transaction.user_id == user_id,
            Transaction.transaction_type == "expense",
            func.lower(Transaction.category) == budget.category.strip().lower(),
            Transaction.transaction_date >= budget.period_start,
            Transaction.transaction_date <= budget.period_end,
        )
    )
    spent = Decimal(str(result.scalar_one()))
    remaining = budget.amount - spent
    percentage = (spent / budget.amount * 100) if budget.amount else Decimal("0")
    return {"budget": budget, "spent": spent, "remaining": remaining, "percentage_used": percentage}
