"""
One-time backfill script: generate embeddings for all transactions that
currently have embedding = NULL in the database.

Run from the project root:
    .\\venv\\Scripts\\python scripts\\backfill_embeddings.py
"""

import asyncio
import sys
import os

# Allow importing from app/
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select
from app.db.session import AsyncSessionLocal
from app.models.transaction import Transaction
from app.services.embeddings import build_transaction_chunk, embed_text


async def backfill() -> None:
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Transaction).where(Transaction.embedding.is_(None))
        )
        rows = result.scalars().all()
        print(f"[Backfill] Found {len(rows)} transactions without embeddings.")

        success = 0
        failed = 0
        for tx in rows:
            chunk = build_transaction_chunk(tx)
            print(f"  → TX #{tx.id}: {chunk[:80]}...")
            vector = await embed_text(chunk)
            if vector is not None:
                tx.embedding = vector
                success += 1
            else:
                failed += 1
                print(f"    ✗ Embedding failed for TX #{tx.id} — skipping")

        await db.commit()
        print(f"\n[Backfill] Done. {success} embedded, {failed} skipped.")


if __name__ == "__main__":
    asyncio.run(backfill())
