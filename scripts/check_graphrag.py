r"""Check the optional arxiv-graphrag service: health, auth, and one question turned into a finding.

Run from the project root (the Graph Rag stack must be up):
    .\.venv\Scripts\python.exe scripts/check_graphrag.py "What is retrieval-augmented generation?"
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import httpx  # noqa: E402

from config import Settings  # noqa: E402
from graphrag_client import GraphRAGClient  # noqa: E402


async def main() -> int:
    settings = Settings.from_env()
    if not settings.graphrag_url:
        print("[SKIP] GRAPHRAG_URL is not set in .env, so the GraphRAG source is off.")
        return 0
    base = settings.graphrag_url
    print(f"GraphRAG at {base}  (token {'set' if settings.graphrag_token else 'not set'})")

    async with httpx.AsyncClient(timeout=10) as client:
        try:
            health = await client.get(f"{base}/health")
        except httpx.HTTPError as exc:
            print(f"[FAIL] cannot reach {base}: {type(exc).__name__}. Is the backend (port 8000) running?")
            return 1
        print(f"  /health: {health.status_code} {health.text[:200]}")
        headers = {"X-API-Key": settings.graphrag_token} if settings.graphrag_token else {}
        stats = await client.get(f"{base}/stats", headers=headers)
        if stats.status_code == 401:
            print("[FAIL] 401: GRAPHRAG_TOKEN here must equal API_KEY in the Graph Rag .env")
            return 1
        print(f"  /stats: {stats.status_code}")

    question = " ".join(sys.argv[1:]).strip() or "What is retrieval-augmented generation?"
    print(f"\nAsking: {question}")
    finding = await GraphRAGClient(settings).lookup(question)
    if finding is None:
        print("[WARN] no usable cited answer for this question (the papers may not cover it)")
        return 0
    for key in ("claim", "snippet", "url", "title"):
        print(f"  {key}: {finding[key][:300]}")
    print("[ OK ]")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
