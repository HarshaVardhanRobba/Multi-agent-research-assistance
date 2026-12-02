"""The HTTP API in src/api.py, through FastAPI's test client, with fake services."""

import json

import pytest
from fastapi.testclient import TestClient

from api import create_app
from config import Settings
from fakes import TOKEN, make_orchestrator

AUTH = {"Authorization": f"Bearer {TOKEN}"}
QUESTION = {"question": "How does Redis persist data to disk?"}


@pytest.fixture
def make_client(monkeypatch):
    def build(**settings_kw):
        orch, llm, tavily = make_orchestrator(monkeypatch, **settings_kw)
        return TestClient(create_app(orch.s.settings, orchestrator=orch), raise_server_exceptions=False), orch
    return build


def events_of(client, run_id, **params):
    with client.stream("GET", f"/research/{run_id}/events", headers=AUTH, params=params) as resp:
        assert resp.status_code == 200
        return [json.loads(line[5:]) for line in resp.iter_lines() if line.startswith("data:")]


def test_refuses_to_start_with_problems():
    with pytest.raises(RuntimeError, match="Cannot start the API"):
        create_app(Settings())


def test_health_needs_no_token(make_client):
    client, _ = make_client()
    with client:
        body = client.get("/health").json()
    assert body == {"status": "ok", "redis": "connected", "cost_cap_active": True,
                    "llm_gateway": "http://gateway.test/v1", "graphrag": False}


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-token-xxxxxxxx"}, {"Authorization": TOKEN}])
def test_bad_tokens_rejected(make_client, headers):
    client, _ = make_client()
    with client:
        assert client.post("/research", json=QUESTION, headers=headers).status_code == 401
        assert client.get("/research/run_000000000000", headers=headers).status_code == 401


def test_full_flow(make_client):
    client, orch = make_client()
    with client:
        resp = client.post("/research", json=QUESTION, headers=AUTH)
        assert resp.status_code == 202
        run_id = resp.json()["run_id"]
        assert run_id.startswith("run_") and len(run_id) == 16

        events = events_of(client, run_id)
        assert events[0]["type"] == "run_queued" and events[-1]["type"] == "report_completed"
        assert [e["seq"] for e in events] == list(range(1, len(events) + 1))

        state = client.get(f"/research/{run_id}", headers=AUTH).json()
        assert state["status"] == "completed" and state["report"]["cited_ids"] == ["F-001"]

        trace = client.get(f"/research/{run_id}/trace", headers=AUTH).json()
        nodes = {s["node"] for s in trace["steps"]}
        assert {"planner", "researcher", "supervisor", "writer"} <= nodes
        assert all("latency_ms" in s and "input_tokens" in s for s in trace["steps"])

        later = events_of(client, run_id, after=3)
        assert later[0]["seq"] == 4


@pytest.mark.parametrize("key", ["budget_overrides", "budget"])
def test_overrides_only_lower(make_client, key):
    client, orch = make_client()
    with client:
        body = {**QUESTION, key: {"max_total_tokens": 2000, "max_total_searches": 999}}
        run_id = client.post("/research", json=body, headers=AUTH).json()["run_id"]
        events_of(client, run_id)
        budget = client.get(f"/research/{run_id}", headers=AUTH).json()["budget"]
    assert budget["max_total_tokens"] == 2000
    assert budget["max_total_searches"] == 15  # higher than the server value: ignored


@pytest.mark.parametrize(
    "body",
    [{"question": "short"}, {**QUESTION, "extra": 1}, {**QUESTION, "budget_overrides": {"writer_reserve_fraction": 0}}],
)
def test_bad_requests_rejected(make_client, body):
    client, _ = make_client()
    with client:
        assert client.post("/research", json=body, headers=AUTH).status_code == 422


@pytest.mark.parametrize("bad_id", ["run_XYZ", "run_0000000000000", "abc", "run_ABCDEF123456"])
def test_bad_run_ids(make_client, bad_id):
    client, _ = make_client()
    with client:
        assert client.get(f"/research/{bad_id}", headers=AUTH).status_code == 422


def test_unknown_run_is_404(make_client):
    client, _ = make_client()
    with client:
        for path in ["", "/trace", "/events"]:
            assert client.get(f"/research/run_000000000000{path}", headers=AUTH).status_code == 404


def test_rate_limit(make_client):
    client, _ = make_client(rate_limit_per_minute=3)
    with client:
        codes = [client.get("/research/run_000000000000", headers=AUTH).status_code for _ in range(4)]
    assert codes == [404, 404, 404, 429]


def test_internal_errors_are_hidden(make_client, monkeypatch):
    client, orch = make_client()

    async def boom(*a, **kw):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(orch.store, "load", boom)
    with client:
        resp = client.get("/research/run_000000000000", headers=AUTH)
    assert resp.status_code == 500
    assert resp.json() == {"detail": "internal server error"}
    assert "secret" not in resp.text
