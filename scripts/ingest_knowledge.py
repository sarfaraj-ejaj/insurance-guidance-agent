"""Load the synthetic knowledge corpus into Postgres (embeds with the local bge-m3 model).

Usage (in the dev container): just ingest
Needs: Postgres up (just up), migrations applied (just migrate), Ollama running with bge-m3.
"""

import asyncio
import sys

from guidance_db import PgPassageStore
from guidance_db.session import make_engine
from guidance_knowledge import ingest, load_sources
from guidance_llm import create_gateway


async def main(directory: str) -> None:
    store = PgPassageStore(make_engine())  # guidance_app role: owns DML on the table
    report = await ingest(load_sources(directory), store, create_gateway())
    print(report)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "knowledge/synthetic"))
