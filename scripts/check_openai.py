r"""List the chat models your OpenAI key can use, then test one with a structured call.

Run from the project root:
    .\.venv\Scripts\python.exe scripts/check_openai.py              # tests OPENAI_MODEL (or PLANNER_MODEL)
    .\.venv\Scripts\python.exe scripts/check_openai.py gpt-4o-mini  # tests the model you name
Costs a fraction of a cent: one short call.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from openai import AsyncOpenAI  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from budget import BudgetService  # noqa: E402
from config import Settings  # noqa: E402
from llm import LLM  # noqa: E402

SKIP = ("embedding", "whisper", "tts", "dall-e", "audio", "realtime", "transcribe", "image", "moderation", "search")


class Capital(BaseModel):
    """The capital city of a country."""

    country: str
    capital: str


async def main() -> int:
    settings = Settings.from_env()
    if not settings.openai_api_key:
        print("[FAIL] OPENAI_API_KEY is not set in .env")
        return 1
    client = AsyncOpenAI(api_key=settings.openai_api_key, timeout=30.0)

    try:
        models = sorted(m.id for m in (await client.models.list()).data)
    except Exception as exc:
        print(f"[FAIL] could not list models: {type(exc).__name__}: {exc}")
        return 1
    chat = [m for m in models if not any(s in m for s in SKIP)]
    print(f"Your key can see {len(models)} models; {len(chat)} look like chat models:")
    for m in chat:
        print(f"  {m}")

    model = sys.argv[1] if len(sys.argv) > 1 else (settings.planner_model or "")
    if not model:
        print("\n[FAIL] no model to test: set OPENAI_MODEL in .env or pass one as an argument")
        return 1
    if model not in models:
        print(f"\n[WARN] {model} is not in the list above; trying it anyway")

    llm = LLM(settings, BudgetService(settings), client=client)
    result = await llm.structured(
        "You answer geography questions.", "What is the capital of France?", Capital, model, 300
    )
    print(f"\nTesting {model} with a forced function call...")
    if result.parsed is None:
        print(f"[FAIL] {result.error}")
        if "max_completion_tokens" in (result.error or "") or "cut off" in (result.error or ""):
            print("       A reasoning model may need OPENAI_REASONING_EFFORT set low in .env.")
        return 1
    print(f"  parsed: {result.parsed.model_dump()}")
    print(f"  tokens: {result.input_tokens} in, {result.output_tokens} out; attempts: {result.attempts}; "
          f"cost: ${result.cost_usd:.6f}" + ("" if settings.model_prices else " (no prices set)"))
    if result.parsed.capital.strip().lower() != "paris":
        print("[FAIL] the model answered, but wrongly")
        return 1
    print("[ OK ]")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
