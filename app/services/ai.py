import asyncio
import json
import re
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.utils.date_ranges import calendar_date_range, local_today, previous_calendar_period
from app.models.budget import Budget
from app.schemas.budgets import (
    BudgetCreate,
    BudgetDeleteToolArguments,
    BudgetUpdate,
    BudgetUpdateToolArguments,
)
from app.schemas.transactions import TransactionCreate,TransactionUpdate
from app.services.finance import (
    budget_status,
    create_budget,
    delete_budget,
    find_user_budgets,
    spending_summary,
    update_budget,
)
from app.services.transactions import create_transaction,get_transaction,update_transaction,delete_transaction


# class FinanceIntent(BaseModel):
#     action: Literal[
#         "conversation",
#         "add_expense",
#         "update_expense",
#         "delete_expense",
#         "get_spending_summary",
#         "set_budget",
#         "get_budget_status",
#         "search_expenses",   # RAG: semantic search over past transactions
#     ]
#     reply: str = ""
#     target_id: int | None = None 
#     amount: float | None = None
#     category: str | None = None
#     merchant: str | None = None
#     notes: str | None = None
#     transaction_date: str | None = None
#     from_date: str | None = None
#     to_date: str | None = None
#     period_start: str | None = None
#     period_end: str | None = None
#     as_of: str | None = None
#     search_query: str | None = None   # used by search_expenses


def _transaction_result(transaction) -> dict:
    return {"id": transaction.id, "amount": str(transaction.amount), "category": transaction.category, "merchant": transaction.merchant, "transaction_date": transaction.transaction_date.isoformat()}


def _budget_result(budget) -> dict:
    return {"id": budget.id, "amount": str(budget.amount), "category": budget.category, "period_start": budget.period_start.isoformat(), "period_end": budget.period_end.isoformat()}


def _format_tool_reply(name: str, result: dict) -> str:
    if "error" in result:
        return f"I could not complete that request: {result['error']}"
    if name == "add_expense":
        item = result["transaction"]
        merchant = f" at {item['merchant']}" if item.get("merchant") else ""
        return f"Done. I added an expense of {item['amount']} under {item['category']}{merchant} for {item['transaction_date']}."
    if name == "get_spending_summary":
        categories = ", ".join(f"{item['category']}: {item['total']}" for item in result["by_category"][:5]) or "no expense categories"
        return f"From {result['from_date']} to {result['to_date']}, your expenses were {result['total_expenses']}, income was {result['total_income']}, and net was {result['net']}. Top categories: {categories}."
    if name == "set_budget":
        item = result["budget"]
        return f"Done. I set a {item['category']} budget of {item['amount']} from {item['period_start']} to {item['period_end']}."
    if name == "update_budget":
        item = result["budget"]
        return f"Done. I updated the {item['category']} budget to {item['amount']} for {item['period_start']} to {item['period_end']}."
    if name == "get_budget_status":
        if not result["budgets"]:
            return f"You have no active budgets on {result['as_of']}."
        items = "; ".join(f"{item['budget']['category']}: spent {item['spent']} of {item['budget']['amount']}, remaining {item['remaining']}" for item in result["budgets"])
        return f"Budget status for {result['as_of']}: {items}."
    if name == "update_expense":
        item = result["transaction"]
        return f"Done. I updated that expense to {item['amount']} under {item['category']}."
    if name == "delete_expense":
        return f"Done. I removed that expense."
    if name == "search_expenses":
        results = result.get("results", [])
        if not results:
            return result.get("message", "No matching expenses found.")
        lines = ["Here are the most relevant expenses I found:"]
        for item in results:
            merchant = f" at {item['merchant']}" if item.get("merchant") else ""
            lines.append(f"  • {item['transaction_date']} — {item['category']}{merchant}: {item['amount']}")
        return "\n".join(lines)
    return "The finance action completed."


async def _run_tool(
    db: AsyncSession, user_id: int, name: str, arguments: dict,
    conversation_id: int | None = None,
) -> dict:
    try:
        if name in ["add_expense","add_income"]:
            transaction_type = (
                "income" if name == "add_income" else "expense"
            )
            
            transaction = await create_transaction(db, user_id, TransactionCreate.model_validate({**arguments, "transaction_type": transaction_type}))
            return {"saved": True, "transaction": _transaction_result(transaction)}
        if name == "get_spending_summary":
            if arguments.get("period"):
                as_of = date.fromisoformat(arguments["as_of"]) if arguments.get("as_of") else None
                if arguments.get("previous_period"):
                    from_date, to_date = previous_calendar_period(arguments["period"], as_of)
                else:
                    from_date, to_date = calendar_date_range(arguments["period"], as_of)
            elif arguments.get("from_date") and arguments.get("to_date"):
                from_date = date.fromisoformat(arguments["from_date"])
                to_date = date.fromisoformat(arguments["to_date"])
            else:
                raise ValueError("Provide from_date and to_date, or a calendar period")
            if from_date > to_date:
                raise ValueError("from_date must be before to_date")
            return (await spending_summary(db, user_id, from_date, to_date)).model_dump(mode="json")
        if name == "set_budget":
            budget = await create_budget(db, user_id, BudgetCreate.model_validate(arguments))
            return {"saved": True, "budget": _budget_result(budget)}
        if name in {"update_budget", "delete_budget"}:
            tool_arguments = (
                BudgetUpdateToolArguments.model_validate(arguments)
                if name == "update_budget"
                else BudgetDeleteToolArguments.model_validate(arguments)
            )
            category = tool_arguments.category
            matches = await find_user_budgets(
                db,
                user_id,
                category,
                period_start=tool_arguments.period_start,
                period_end=tool_arguments.period_end,
            )
            if not matches:
                return {"status": "not_found", "category": category.strip()}
            if len(matches) > 1:
                return {
                    "status": "ambiguous",
                    "category": category.strip(),
                    "budgets": [_budget_result(budget) for budget in matches],
                }

            budget = matches[0]
            if name == "update_budget":
                data = BudgetUpdate.model_validate({"amount": tool_arguments.amount})
                updated = await update_budget(db, user_id, budget.id, data)
                if updated is None:
                    return {"status": "not_found", "category": category.strip()}
                return {"status": "updated", "budget": _budget_result(updated)}

            return {
                "status": "confirmation_required",
                "budget": _budget_result(budget),
                "pending_budget_deletion": {
                    "budget_id": budget.id,
                    "user_id": user_id,
                    "conversation_id": conversation_id,
                    "category": budget.category,
                    "amount": str(budget.amount),
                    "period_start": budget.period_start.isoformat(),
                    "period_end": budget.period_end.isoformat(),
                },
            }
        if name == "get_budget_status":
            day = date.fromisoformat(arguments["as_of"]) if arguments.get("as_of") else local_today()
            rows = await db.execute(select(Budget).where(Budget.user_id == user_id, Budget.period_start <= day, Budget.period_end >= day))
            budgets = []
            for budget in rows.scalars().all():
                item = await budget_status(db, user_id, budget)
                budgets.append({"budget": _budget_result(budget), "spent": str(item["spent"]), "remaining": str(item["remaining"]), "percentage_used": str(item["percentage_used"])})
            return {"as_of": day.isoformat(), "budgets": budgets}
        if name == "update_expense":
            target_id = arguments.get("target_id")
            if not target_id:
                return {"error": "No transaction ID provided to update"}
            tx = await get_transaction(db, user_id, target_id)
            if not tx:
                return {"error": f"Transaction #{target_id} not found"}
            update_data = TransactionUpdate.model_validate(arguments)
            updated = await update_transaction(db, tx, update_data)
            return {"updated": True, "transaction": _transaction_result(updated)}
        if name == "delete_expense":
            target_id = arguments.get("target_id")
            if not target_id:
                return {"error": "No transaction ID provided to delete"}
            tx = await get_transaction(db, user_id, target_id)
            if not tx:
                return {"error": f"Transaction #{target_id} not found"}
            await delete_transaction(db, tx)
            return {"deleted": True, "transaction_id": target_id}
        if name == "search_expenses":
            from app.services.embeddings import semantic_search_expenses
            query_text = arguments.get("search_query") or arguments.get("query", "")
            if not query_text:
                return {"results": [], "message": "No search query provided."}
            transactions = await semantic_search_expenses(db, user_id, query_text)
            if not transactions:
                return {"results": [], "message": "No matching expenses found."}
            return {"results": [_transaction_result(t) for t in transactions]}
        return {"error": f"Unknown action: {name}"}
    except Exception as exc:
        return {"error": str(exc)}


def _expense_category(description: str) -> str:
    food_terms = {"biriyani", "biryani", "food", "dinner", "lunch", "breakfast", "restaurant", "groceries"}
    return "Food" if any(term in description.lower() for term in food_terms) else "Other"


async def _fast_reply(db: AsyncSession, user_id: int, message: str) -> tuple[str, list[str], dict] | None:
    text = message.strip().lower()
    if text in {"hi", "hello", "hey", "hello jarvis", "hi jarvis"}:
        return "Hello! I can add expenses, show spending summaries, and check your budgets. What would you like to do?", [], {}
    if text in {"show my expenses", "show expenses", "my expenses"}:
        return "Tell me a period such as 'last 7 days' or 'this month'.", [], {}
    calendar_match = re.fullmatch(r"(?:show|what(?:'s| is)?|how much did i spend) (?:my )?(today|this week|this month|this year|yesterday|last week|last month|last year)(?: spending| expenses)?", text)
    if calendar_match:
        requested_period = calendar_match.group(1)
        period = {
            "today": "daily", "yesterday": "daily",
            "this week": "weekly", "last week": "weekly",
            "this month": "monthly", "last month": "monthly",
            "this year": "yearly", "last year": "yearly",
        }[requested_period]
        as_of = local_today()
        if requested_period == "yesterday":
            as_of -= timedelta(days=1)
        if requested_period.startswith("last ") and requested_period != "yesterday":
            from_date, to_date = previous_calendar_period(period, as_of)
        else:
            from_date, to_date = calendar_date_range(period, as_of)
        summary = (await spending_summary(db, user_id, from_date, to_date)).model_dump(mode="json")
        return _format_tool_reply("get_spending_summary", summary), ["get_spending_summary"], {}
    days_match = re.fullmatch(r"last\s+(\d{1,3})\s+days?", text)
    if days_match:
        days = int(days_match.group(1))
        if days < 1:
            return "Please provide at least one day.", [], {}
        to_date = local_today()
        result = (await spending_summary(db, user_id, to_date - timedelta(days=days - 1), to_date)).model_dump(mode="json")
        return _format_tool_reply("get_spending_summary", result), ["get_spending_summary"], {}
    expense_match = re.fullmatch(r"(?:i\s+)?(?:spent|spend|paid)\s+(?:₹|rs\.?|inr\s*)?(\d+(?:\.\d{1,2})?)\s+(?:for|on|at)\s+(.+?)(?:\s+today)?", text)
    if expense_match:
        amount, description = expense_match.groups()
        transaction = await create_transaction(db, user_id, TransactionCreate(amount=amount, transaction_type="expense", category=_expense_category(description), merchant=description.title()))
        return _format_tool_reply("add_expense", {"saved": True, "transaction": _transaction_result(transaction)}), ["add_expense"], {"transaction_id": transaction.id}
    return None


# def _intent_arguments(intent: FinanceIntent) -> dict:
#     fields = intent.model_dump(exclude_none=True)
#     fields.pop("action", None)
#     fields.pop("reply", None)
#     return fields


def _normalized_confirmation(message: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", message.lower()).split())


def _is_explicit_confirmation(message: str) -> bool:
    return _normalized_confirmation(message) in {
        "yes",
        "confirm",
        "confirm deletion",
        "yes delete it",
        "yes delete that",
        "go ahead",
        "go ahead and delete it",
        "proceed",
        "proceed with deletion",
    }


def _is_explicit_cancellation(message: str) -> bool:
    return _normalized_confirmation(message) in {
        "no",
        "cancel",
        "cancel deletion",
        "do not delete",
        "dont delete",
        "keep it",
    }


def _budget_period_text(budget: dict) -> str:
    return f"{budget['period_start']} to {budget['period_end']}"


def _budget_confirmation_prompt(budget: dict) -> str:
    amount = f" of {budget['amount']}" if budget.get("amount") is not None else ""
    return (
        f"Please confirm deleting the {budget['category']} budget{amount} for "
        f"{_budget_period_text(budget)}. Reply 'yes' to delete this budget, "
        "or 'no' to cancel."
    )


def _budget_match_clarification(operation: str, result: dict) -> str:
    category = result["category"]
    if result["status"] == "not_found":
        return (
            f"I couldn't find a {category} budget matching that request. "
            "Please clarify the category or budget period."
        )
    periods = "; ".join(
        _budget_period_text(budget) for budget in result["budgets"]
    )
    return (
        f"I found multiple {category} budgets ({periods}). "
        f"Which period should I {operation}? I haven't changed anything."
    )


async def generate_finance_reply(
    db: AsyncSession,
    user_id: int,
    message: str,
    history_text: str = "",
    last_transaction_id: int | None = None,
    pending_budget_deletion: dict | None = None,
    conversation_id: int | None = None,
) -> tuple[str, list[str], dict]:
    actions_taken: list[str] = []
    metadata: dict = {}

    if pending_budget_deletion is not None:
        metadata["pending_budget_deletion"] = None
        if (
            pending_budget_deletion.get("user_id") != user_id
            or conversation_id is None
            or pending_budget_deletion.get("conversation_id") != conversation_id
        ):
            return "I couldn't verify that deletion request. No budget was deleted.", actions_taken, metadata
        try:
            budget_id = int(pending_budget_deletion["budget_id"])
        except (KeyError, TypeError, ValueError):
            return "I couldn't verify that deletion request. No budget was deleted.", actions_taken, metadata

        if _is_explicit_confirmation(message):
            deleted = await delete_budget(
                db, user_id, budget_id, expected_budget=pending_budget_deletion
            )
            if not deleted:
                return (
                    "That budget changed or could not be found, so nothing was deleted.",
                    actions_taken,
                    metadata,
                )
            actions_taken.append("delete_budget")
            category = pending_budget_deletion.get("category", "")
            period = (
                f" for {pending_budget_deletion['period_start']} to "
                f"{pending_budget_deletion['period_end']}"
                if pending_budget_deletion.get("period_start")
                and pending_budget_deletion.get("period_end")
                else ""
            )
            return f"Deleted the {category} budget{period}.", actions_taken, metadata

        if _is_explicit_cancellation(message):
            return "Okay, I kept the budget. Nothing was deleted.", actions_taken, metadata

        metadata["pending_budget_deletion"] = pending_budget_deletion
        budget = {
            "category": pending_budget_deletion.get("category", ""),
            "amount": pending_budget_deletion.get("amount"),
            "period_start": pending_budget_deletion.get("period_start", ""),
            "period_end": pending_budget_deletion.get("period_end", ""),
        }
        return _budget_confirmation_prompt(budget), actions_taken, metadata

    fast_reply = await _fast_reply(db, user_id, message)
    if fast_reply:
        reply, actions, fast_metadata = fast_reply
        metadata.update(fast_metadata)
        return reply, actions, metadata
    if not settings.GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=settings.GEMINI_API_KEY)

    finance_tools = types.Tool(
        function_declarations=[
            types.FunctionDeclaration(
                name="add_expense",
                description="Add a new expense transaction.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "amount": types.Schema(type=types.Type.NUMBER, description="Expense amount"),
                        "category": types.Schema(type=types.Type.STRING, description="Category e.g. Food, Auto, Shopping"),
                        "merchant": types.Schema(type=types.Type.STRING, description="Merchant or place name"),
                        "notes": types.Schema(type=types.Type.STRING, description="Optional notes"),
                        "transaction_date": types.Schema(type=types.Type.STRING, description="Date in YYYY-MM-DD"),
                    },
                    required=["amount", "category"],
                ),
            ),
            types.FunctionDeclaration(
                name="add_income",
                description="Add a new income transaction. Use this when the user receives money, salary, freelance payment, bonus, or other earnings.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                properties={
                    "amount": types.Schema(type=types.Type.NUMBER,description="Income amount"),
                    "category": types.Schema(type=types.Type.STRING,description="Income category e.g. Salary, Freelance, Business"),
                    "merchant": types.Schema(type=types.Type.STRING,description="Source of income"),
                    "notes": types.Schema(type=types.Type.STRING),
                    "transaction_date": types.Schema(type=types.Type.STRING,description="Date in YYYY-MM-DD"),
                },
                required=["amount", "category"],),
            ),
            
            types.FunctionDeclaration(
                name="update_expense",
                description="Update an existing expense transaction by ID.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "target_id": types.Schema(type=types.Type.INTEGER, description="Transaction ID to update"),
                        "amount": types.Schema(type=types.Type.NUMBER),
                        "category": types.Schema(type=types.Type.STRING),
                        "merchant": types.Schema(type=types.Type.STRING),
                        "notes": types.Schema(type=types.Type.STRING),
                        "transaction_date": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                    },
                    required=["target_id"],
                ),
            ),
            types.FunctionDeclaration(
                name="delete_expense",
                description="Delete an expense transaction by ID.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "target_id": types.Schema(type=types.Type.INTEGER, description="Transaction ID to delete"),
                    },
                    required=["target_id"],
                ),
            ),
            types.FunctionDeclaration(
                name="get_spending_summary",
                description="Get total expenses, income, net, and category breakdown for a date range. Use this whenever the user asks HOW MUCH they spent or for totals.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "from_date": types.Schema(type=types.Type.STRING, description="Optional custom inclusive start date YYYY-MM-DD"),
                        "to_date": types.Schema(type=types.Type.STRING, description="Optional custom inclusive end date YYYY-MM-DD"),
                        "period": types.Schema(type=types.Type.STRING, description="Use daily, weekly, monthly, or yearly for calendar periods"),
                        "as_of": types.Schema(type=types.Type.STRING, description="Optional date YYYY-MM-DD within the requested historical period"),
                        "previous_period": types.Schema(type=types.Type.BOOLEAN, description="Set true for the complete previous calendar period"),
                    },
                ),
            ),
            types.FunctionDeclaration(
                name="set_budget",
                description="Set a spending budget for a category and date range.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "category": types.Schema(type=types.Type.STRING),
                        "amount": types.Schema(type=types.Type.NUMBER),
                        "period_start": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                        "period_end": types.Schema(type=types.Type.STRING, description="YYYY-MM-DD"),
                    },
                    required=["category", "amount", "period_start", "period_end"],
                ),
            ),
            types.FunctionDeclaration(
                name="get_budget_status",
                description="Check active budgets, spent amount, and remaining amount.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "as_of": types.Schema(type=types.Type.STRING, description="Optional date YYYY-MM-DD"),
                    },
                ),
            ),
            types.FunctionDeclaration(
                name="update_budget",
                description=(
                    "Update the amount of exactly one of the authenticated user's budgets. "
                    "Match by category and any specified period boundaries. If the tool "
                    "reports multiple matches, ask which period; never choose one."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "category": types.Schema(
                            type=types.Type.STRING,
                            description="Existing budget category to identify",
                        ),
                        "amount": types.Schema(
                            type=types.Type.NUMBER,
                            description="New positive budget amount",
                            minimum=0.01,
                        ),
                        "period_start": types.Schema(
                            type=types.Type.STRING,
                            description="Optional exact YYYY-MM-DD start date, only if the user specified it",
                        ),
                        "period_end": types.Schema(
                            type=types.Type.STRING,
                            description="Optional exact YYYY-MM-DD end date, only if the user specified it",
                        ),
                    },
                    required=["category", "amount"],
                ),
            ),
            types.FunctionDeclaration(
                name="delete_budget",
                description=(
                    "Request deletion of exactly one of the authenticated user's budgets. "
                    "Match by category and any specified period boundaries. If multiple "
                    "matches exist, ask which period. This tool only requests confirmation; "
                    "deletion occurs only after the user explicitly confirms."
                ),
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "category": types.Schema(
                            type=types.Type.STRING,
                            description="Existing budget category to identify",
                        ),
                        "period_start": types.Schema(
                            type=types.Type.STRING,
                            description="Optional exact YYYY-MM-DD start date, only if the user specified it",
                        ),
                        "period_end": types.Schema(
                            type=types.Type.STRING,
                            description="Optional exact YYYY-MM-DD end date, only if the user specified it",
                        ),
                    },
                    required=["category"],
                ),
            ),
            types.FunctionDeclaration(
                name="search_expenses",
                description="Semantic RAG search over past transactions by description, merchant, category, or notes. Do NOT use this to calculate totals.",
                parameters=types.Schema(
                    type=types.Type.OBJECT,
                    properties={
                        "search_query": types.Schema(type=types.Type.STRING, description="Descriptive search query"),
                    },
                    required=["search_query"],
                ),
            ),
        ]
    )

    system_instruction = (
        f"You are Jarvis, a helpful personal finance assistant. Today is {local_today().isoformat()}.\n"
        f"Context: Most recent transaction ID is {last_transaction_id}.\n"
        f"Conversation History:\n{history_text or 'None'}\n\n"
        "Use the provided tools whenever you need to read or modify financial data. For daily, weekly, monthly, and yearly totals, call get_spending_summary with period=daily/weekly/monthly/yearly (and as_of for a historical date); set previous_period=true for the complete previous calendar period. Use explicit from_date/to_date only for a user-specified custom range. Weeks start Monday. "
        "You may call multiple tools if needed. Use get_spending_summary for totals/how-much questions, and search_expenses for finding specific past transactions. "
        "For budget updates and deletions, identify budgets by category and exact date range when needed; never guess when multiple budgets match. "
        "Use a budget period only if the user stated it or selected it after clarification; never infer a period. "
        "Deletion always requires an explicit user confirmation, and a delete_budget tool call alone never deletes a budget. "
        "Never invent financial numbers — always base your answer on tool results, and present the final response clearly and naturally to the user. "
        "Match the user's language and script: if they write in Manglish (Malayalam in English letters), reply in Manglish; if in Malayalam script, reply in Malayalam; if in English, reply in English."
    )

    contents: list[types.Content] = [
        types.Content(role="user", parts=[types.Part.from_text(text=message)])
    ]

    models_to_try = [
        settings.GEMINI_MODEL,
        "gemini-3.8-flash",
        "gemini-3.5-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.7-flash",
        "gemini-3.6-flash",
        "gemini-3.1-flash-lite",
        "gemini-flash-latest",
    ]
    unique_models = list(dict.fromkeys(models_to_try))

    for _ in range(5):
        response = None
        for model_name in unique_models:
            for attempt in range(2):
                try:
                    response = await client.aio.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            tools=[finance_tools],
                            system_instruction=system_instruction,
                        ),
                    )
                    break
                except Exception as exc:
                    print(f"========== GEMINI ERROR ({model_name}, Attempt {attempt + 1}) ==========")
                    print(f"{type(exc)}: {exc}")
                    print("==============================================================")
                    await asyncio.sleep(1)
            if response is not None:
                break

        if response is None:
            return "I'm sorry, but my AI service is currently experiencing high demand or rate limits. Please try again in a moment.", actions_taken, metadata

        if response.function_calls:
            if any(fc.name == "delete_budget" for fc in response.function_calls) and len(response.function_calls) > 1:
                return (
                    "I need to handle the budget deletion separately. Please repeat that request.",
                    actions_taken,
                    metadata,
                )
            contents.append(response.candidates[0].content)
            fn_response_parts = []
            for fc in response.function_calls:
                args = dict(fc.args) if fc.args else {}
                tool_result = await _run_tool(
                    db, user_id, fc.name, args, conversation_id=conversation_id
                )
                if tool_result.get("status") == "confirmation_required":
                    metadata["pending_budget_deletion"] = tool_result[
                        "pending_budget_deletion"
                    ]
                    return (
                        _budget_confirmation_prompt(tool_result["budget"]),
                        actions_taken,
                        metadata,
                    )
                if tool_result.get("status") in {"ambiguous", "not_found"}:
                    operation = "update" if fc.name == "update_budget" else "delete"
                    return (
                        _budget_match_clarification(operation, tool_result),
                        actions_taken,
                        metadata,
                    )
                if fc.name in {"update_budget", "delete_budget"} and "error" in tool_result:
                    return (
                        "I couldn't complete that budget request. Check the amount "
                        "and date values, then try again.",
                        actions_taken,
                        metadata,
                    )
                actions_taken.append(fc.name)
                if "transaction" in tool_result and "id" in tool_result["transaction"]:
                    metadata["transaction_id"] = tool_result["transaction"]["id"]
                fn_response_parts.append(
                    types.Part.from_function_response(
                        name=fc.name,
                        response=tool_result,
                    )
                )
            contents.append(types.Content(role="user", parts=fn_response_parts))
            continue

        return (response.text or "How can I help with your finances?"), actions_taken, metadata

    return "I reached the maximum number of tool steps for this request. Please try again.", actions_taken, metadata
