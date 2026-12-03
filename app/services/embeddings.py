"""
Embedding generation and semantic search for the SmartExp RAG system.

Flow:
  1. build_transaction_chunk()  →  converts a Transaction row into a readable text chunk
  2. embed_text()               →  calls Gemini text-embedding-004 → 768-dim float list
  3. semantic_search_expenses() →  embeds a query, then finds nearest transactions via pgvector
"""

from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.transaction import Transaction

from google.genai import types

import os
from dotenv import load_dotenv

load_dotenv()

EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL")
EMBEDDING_DIM = int(os.getenv("EMBEDDING_DIM", "768"))

# ---------------------------------------------------------------------------
# Chunk builder
# ---------------------------------------------------------------------------

def build_transaction_chunk(transaction: Transaction) -> str:
    """
    Convert a Transaction row into the text that will be embedded.

    Example output:
        "Expense of 30.00 under Food at Zomato on 2026-10-25. Notes: late night snack"
    """
    tx_type = transaction.transaction_type.capitalize()          # "Expense" / "Income"
    chunk = f"{tx_type} of {transaction.amount} under {transaction.category}"
    if transaction.merchant:
        chunk += f" at {transaction.merchant}"
    chunk += f" on {transaction.transaction_date.isoformat()}."
    if transaction.notes:
        chunk += f" Notes: {transaction.notes}"
        
    #print(f"chunk :{chunk}")
    return chunk


# ---------------------------------------------------------------------------
# Embedding generation
# ---------------------------------------------------------------------------

async def embed_text(text: str) -> Optional[list[float]]:
    """
    Call Gemini text-embedding-004 and return a 768-dimensional vector.
    Returns None on any failure — callers must handle the None case gracefully.
    """
    try:
        from google import genai  # local import keeps startup fast when not needed

        client = genai.Client(api_key=settings.GEMINI_API_KEY)
        response = await client.aio.models.embed_content(
            model=EMBEDDING_MODEL,
            contents=text,
            config=types.EmbedContentConfig(
                output_dimensionality=EMBEDDING_DIM
            ),
        )
        if not response.embeddings:
            return None

        embedding = response.embeddings[0].values

        if not embedding or len(embedding) != EMBEDDING_DIM:
            return None

        print(f"Embedding generated successfully. Dimensions: {len(embedding)}")
        return embedding

    except Exception as exc:
        #print(f"[Embedding] Failed: {exc}")
        return None


# ---------------------------------------------------------------------------
# Semantic search
# ---------------------------------------------------------------------------

async def semantic_search_expenses(
    db: AsyncSession,
    user_id: int,
    query: str,
    limit: int = 5,
) -> list[Transaction]:
    """
    Embed `query` and return the `limit` most semantically similar transactions
    for this user, ordered by cosine distance (nearest first).

    Uses pgvector's <=> cosine-distance operator.
    Returns an empty list if embedding fails or no results exist.
    """
    query_vector = await embed_text(query)
    if not query_vector:
        return []

    # Build the vector literal that pgvector understands: '[0.1, 0.2, ...]'
    vector_literal = "[" + ",".join(str(v) for v in query_vector) + "]"

    from sqlalchemy import text as sa_text

    stmt = (
        select(Transaction)
        .where(
            Transaction.user_id == user_id,
            Transaction.embedding.is_not(None),
        )
        .order_by(
            # <=> is cosine distance; lower = more similar
            Transaction.embedding.op("<=>")(sa_text(f"'{vector_literal}'::vector"))
        )
        .limit(limit)
    )
    result = await db.execute(stmt)
    #print(f"result after search :{result}")
    return list(result.scalars().all())
