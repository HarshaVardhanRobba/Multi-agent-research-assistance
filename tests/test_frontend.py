"""The Streamlit frontend (frontend/app.py) and its API client, with no network and no real API."""

import json
from pathlib import Path

import httpx
import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

import api_client  # noqa: E402
from api_client import ApiClient, ApiError  # noqa: E402

APP = str(Path(__file__).resolve().parent.parent / "frontend" / "app.py")
RUN_ID = "run_0123456789ab"

STATE = {
    "run_id": RUN_ID, "question": "How does Redis persist data?", "status": "completed", "stage": "written",
    "finished": True, "attempts": 1, "error": None,
    "plan": {"objective_summary": "Explain persistence.", "scope": "", "sub_questions": [
        {"id": "SQ-1", "question": "How does AOF work?", "rationale": "r", "search_queries": ["redis aof"],
         "expected_evidence": "docs"}]},
    "sub_questions": {"SQ-1": "completed"},
    "counts": {"findings": 1, "sources": 1, "decisions": 1},
    "budget": {"tokens_used": 1200, "max_total_tokens": 150000, "cost_usd": 0.0004, "max_cost_usd": 1.0,
               "cost_cap_active": True, "searches_used": 1, "max_total_searches": 15, "active_seconds": 61.0,
               "max_duration_seconds": 240, "exceeded_reason": None},
    "report": {"title": "Redis persistence", "summary": "s", "sections": [], "limitations": [], "cited_ids": ["F-001"],
               "stripped_ids": [], "uncited_sentences": [], "weak_support_ids": [], "fallback": False,
               "markdown": "# Redis persistence\n\nAOF logs every write [F-001].\n\n## References\n\n"
                           "- [F-001] Docs. https://redis.io/docs (retrieved 2026-11-30)\n"},
}
TRACE = {
    "run_id": RUN_ID, "status": "completed",
    "steps": [{"step": 1, "node": "planner", "agent": "planner", "input": {}, "output": {}, "tool_calls": [],
               "input_tokens": 100, "output_tokens": 50, "cost_usd": 0.0001, "latency_ms": 900.0, "error": None,
               "at": "2026-11-30T00:00:00Z"}],
    "decisions": [{"sub_question_id": "SQ-1", "decision": "approve", "reasoning": "covered", "refined_queries": [],
                   "deterministic": False, "at": "2026-11-30T00:00:00Z"}],
    "sources": [{"canonical_url": "https://redis.io/docs", "domain": "redis.io", "title": "Docs", "status": "success",
                 "detail": None, "http_status": 200, "chars": 5000, "sub_question_id": "SQ-1"}],
    "findings": [{"finding_id": "F-001", "sub_question_id": "SQ-1", "claim": "AOF logs writes.",
                  "snippet": "AOF logs every write.", "source_url": "https://redis.io/docs", "source_title": "Docs",
                  "retrieved_at": "2026-11-30T00:00:00Z", "origin": "web"}],
}
EVENTS = [
    {"seq": 1, "type": "run_queued", "data": {}},
    {"seq": 2, "type": "planner_done", "data": {"sub_questions": 1}},
    {"seq": 3, "type": "select_done", "data": {"sub_questions": {"SQ-1": 1}}},
    {"seq": 4, "type": "report_completed", "data": {"status": "completed"}},
]


class FakeClient:
    base_url = "http://api.test"
    started: list = []

    def __init__(self, *a, **kw):
        self.finished = True

    def health(self):
        return {"status": "ok", "redis": "connected", "cost_cap_active": True, "graphrag": True}

    def start(self, question, overrides=None):
        FakeClient.started.append((question, overrides))
        return {"run_id": RUN_ID, "status": "queued"}

    def run(self, run_id):
        if run_id != RUN_ID:
            raise ApiError("No run with that id (runs are kept for 24 hours).")
        return STATE

    def trace(self, run_id):
        return TRACE

    def events(self, run_id, after=0):
        yield from EVENTS


@pytest.fixture
def app(monkeypatch):
    FakeClient.started = []
    monkeypatch.setattr(api_client, "ApiClient", FakeClient)
    return AppTest.from_file(APP, default_timeout=30)


def test_form_renders_and_api_status(app):
    app.run()
    assert not app.exception
    assert app.header[0].value == "Ask a research question"
    assert any("API connected" in s.value for s in app.success)


def test_short_question_warns(app):
    app.run()
    app.text_area[0].input("short")
    app.get("form_submit_button")[0].click()
    app.run()
    assert any("at least 10 characters" in w.value for w in app.warning)
    assert FakeClient.started == []


def test_submit_starts_run_and_shows_report(app):
    app.run()
    app.text_area[0].input("How does Redis persist data to disk?")
    app.get("form_submit_button")[0].click()
    app.run()
    assert not app.exception
    assert FakeClient.started == [("How does Redis persist data to disk?", None)]
    assert app.query_params["run"] == RUN_ID
    text = " ".join(m.value for m in app.markdown)
    assert "AOF logs every write [F-001]" in text
    assert "<https://redis.io/docs>" in text  # URLs are clickable
    assert [t.label for t in app.tabs] == ["Report", "Sub-questions", "Findings", "Sources", "Trace"]
    assert any(m.label == "Citations" and m.value == "1" for m in app.metric)


def test_lowered_budget_is_sent(app):
    app.run()
    app.slider[0].set_value(2)  # sub-questions
    app.text_area[0].input("How does Redis persist data to disk?")
    app.get("form_submit_button")[0].click()
    app.run()
    assert FakeClient.started[0][1] == {"max_sub_questions": 2}


def test_open_unknown_run_shows_error(app):
    app.query_params["run"] = "run_ffffffffffff"
    app.run()
    assert not app.exception
    assert any("No run with that id" in e.value for e in app.error)


# ── api_client against a mock transport ──────────────────────────────────


def _client(handler) -> ApiClient:
    return ApiClient("http://api.test", "tok", transport=httpx.MockTransport(handler))


def test_client_sends_bearer_token_and_overrides():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(202, json={"run_id": RUN_ID})

    assert _client(handler).start("question text", {"max_total_tokens": 5000})["run_id"] == RUN_ID
    assert seen == {"auth": "Bearer tok", "body": {"question": "question text",
                                                  "budget_overrides": {"max_total_tokens": 5000}}}


@pytest.mark.parametrize("code, words", [(401, "token"), (429, "Too many"), (404, "No run"), (500, "500")])
def test_client_turns_errors_into_messages(code, words):
    client = _client(lambda r: httpx.Response(code, json={"detail": "x"}))
    with pytest.raises(ApiError, match=words):
        client.run(RUN_ID)


def test_client_validation_message():
    detail = [{"loc": ["body", "question"], "msg": "String should have at least 10 characters"}]
    with pytest.raises(ApiError, match="question: String should have at least 10"):
        _client(lambda r: httpx.Response(422, json={"detail": detail})).start("short")


def test_client_unreachable_api():
    def boom(request):
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ApiError, match="Cannot reach"):
        _client(boom).run(RUN_ID)
    assert _client(boom).health() == {"status": "unreachable"}


def test_client_streams_events():
    body = "".join(f"event: {e['type']}\nid: {e['seq']}\ndata: {json.dumps(e)}\n\n" for e in EVENTS)
    client = _client(lambda r: httpx.Response(200, text=body, headers={"content-type": "text/event-stream"}))
    assert [e["seq"] for e in client.events(RUN_ID)] == [1, 2, 3, 4]
