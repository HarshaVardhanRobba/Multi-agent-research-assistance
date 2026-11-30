r"""Part 6 live check: sources rules, SSRF guard, real page fetches, Tavily, Redis store.
Needs Redis running and TAVILY_API_KEY set.

Run from the project root in PowerShell:
    .\.venv\Scripts\python.exe scripts/check_part6.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import asyncio, warnings; warnings.filterwarnings("ignore")
from sources import *
from models import *
from config import Settings
from search import TavilySearch
from extract import is_public_url, PageExtractor
from store import Store

print(canonicalize_url("HTTPS://WWW.Example.COM:443/a/b/?utm_source=x&id=3&fbclid=z#frag"), domain_of("https://www.Example.com/x"))
recs=[SourceRecord(canonical_url="https://a.com/1",domain="a.com",status=SourceStatus.SUCCESS,sub_question_id="s")]
p=SourcePolicy(1); print(p.evaluate("https://a.com/1/#x",recs).status, p.evaluate("https://a.com/2",recs).status, p.evaluate("https://b.com",recs).allowed)
print(passage_in_text("“Hello   World”", 'say "hello world" now'), passage_in_text("invented", "real text"))
print(validate_citations("A [F-001]. B [F-001, F-009]. C [F-009].", ["F-001"]))
f=Finding(finding_id="F-001",sub_question_id="s",claim="Redis stores run state as JSON",snippet="Redis keeps state",source_url="https://a.com/1",source_title="A")
txt="Redis stores the run state as JSON strings [F-001]. Bananas grow quickly in tropical climates everywhere [F-001]. This sentence has eight or more words without citations."
print(uncited_sentences(txt), weak_support_ids(txt,[f]), reference_lines([f],["F-001"]))

async def main():
    s=Settings.from_env()
    for u in ["http://127.0.0.1/","http://169.254.169.254/","http://localhost:6379","http://10.0.0.1","https://example.com","file:///etc/passwd"]:
        print(u, await is_public_url(u))
    ex=PageExtractor(s)
    for u in ["https://en.wikipedia.org/wiki/Redis","http://127.0.0.1:6379/","https://httpbin.org/status/429","https://httpbin.org/redirect-to?url=http://127.0.0.1/"]:
        pg=await ex.fetch(u); print(u, pg.status.value, pg.http_status, pg.chars, pg.title[:40], pg.detail[:60])
    await ex.aclose()
    r=await TavilySearch(s.tavily_api_key).search("Redis append only file persistence", 3)
    print("tavily", r.status.value, len(r.hits), [h.url for h in r.hits], r.detail[:100])
    print("bad key", (await TavilySearch("tvly-bad").search("x",1)).status.value)

    st=Store.from_url(s.redis_url, 60); print("ping", await st.ping())
    b=BudgetState(max_sub_questions=1,max_searches_per_sub_question=1,max_total_searches=1,max_total_tokens=1,max_cost_usd=1,max_duration_seconds=1,max_revision_attempts=1,writer_reserve_fraction=.25,writer_reserve_seconds=1)
    run=RunState(run_id="t1",question="q",budget=b)
    await st.commit(run,"plan"); print("active", "t1" in await st.list_active(), (await st.load("t1")).run_id, (await st.snapshot("t1","plan")) is not None)
    run.status=RunStatus.COMPLETED; await st.commit(run); print("active after finish", "t1" in await st.list_active())
    await st.cache_put("t1","k",{"a":1}); print("cache", await st.cache_get("t1","k"), await st.cache_get("t2","k"))
    t=Store.new_lock_token(); print("lock", await st.acquire_lock("t1",t,5), await st.acquire_lock("t1","other",5), await st.refresh_lock("t1","wrong",5), await st.refresh_lock("t1",t,5), await st.release_lock("t1","wrong"), await st.release_lock("t1",t))
    print("rl", [await st.rate_limited("ip-test",2,60) for _ in range(3)])
    await st.r.delete("run:t3:events","run:t3:seq")
    await st.emit("t3","started"); await st.emit("t3","step")
    async def later():
        await asyncio.sleep(0.5); await st.emit("t3","step2"); await st.emit("t3","report_completed")
    task=asyncio.create_task(later())
    got=[(e["seq"],e["type"]) async for e in st.subscribe("t3")]
    print("stream", got, "history after 2:", [e["seq"] for e in await st.history("t3",2)])
    await task; await st.r.delete("run:t1","run:t1:snap:plan","run:t1:cache:k","run:t3:events","run:t3:seq"); await st.aclose()
asyncio.run(main())
