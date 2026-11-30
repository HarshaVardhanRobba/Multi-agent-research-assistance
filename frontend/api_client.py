"""Talks to the research API. Runs server-side inside Streamlit, so the bearer token never reaches the browser."""

from __future__ import annotations

import json
import os
from typing import Any, Iterator, Optional

import httpx

DEFAULT_BASE_URL = "http://localhost:8001"


class ApiError(Exception):
    """A readable message for the UI."""


def _detail(resp: httpx.Response) -> str:
    try:
        detail = resp.json().get("detail")
    except ValueError:
        return resp.text[:300] or f"HTTP {resp.status_code}"
    if isinstance(detail, list):  # FastAPI validation errors
        return "; ".join(f"{'.'.join(str(p) for p in d.get('loc', [])[1:])}: {d.get('msg')}" for d in detail)
    return str(detail)


class ApiClient:
    def __init__(self, base_url: Optional[str] = None, token: Optional[str] = None, transport=None):
        self.base_url = (base_url or os.getenv("API_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.token = token if token is not None else os.getenv("API_AUTH_TOKEN", "")
        self._transport = transport

    def _client(self, timeout: httpx.Timeout | float = 15.0) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=timeout,
            transport=self._transport,
        )

    def _call(self, method: str, path: str, **kwargs) -> Any:
        try:
            with self._client() as client:
                resp = client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ApiError(f"Cannot reach the research API at {self.base_url} ({type(exc).__name__}).") from exc
        if resp.status_code == 401:
            raise ApiError("The API rejected the token. API_AUTH_TOKEN must match the API's .env.")
        if resp.status_code == 429:
            raise ApiError("Too many requests this minute. Wait a moment and try again.")
        if resp.status_code == 404:
            raise ApiError("No run with that id (runs are kept for 24 hours).")
        if resp.status_code == 422:
            raise ApiError(f"The API refused the request: {_detail(resp)}")
        if resp.status_code >= 400:
            raise ApiError(f"The API returned {resp.status_code}: {_detail(resp)}")
        return resp.json()

    def health(self) -> dict:
        try:
            with self._client(5.0) as client:
                resp = client.get("/health")
            return resp.json()
        except (httpx.HTTPError, ValueError):
            return {"status": "unreachable"}

    def start(self, question: str, overrides: Optional[dict] = None) -> dict:
        body: dict[str, Any] = {"question": question}
        if overrides:
            body["budget_overrides"] = overrides
        return self._call("POST", "/research", json=body)

    def run(self, run_id: str) -> dict:
        return self._call("GET", f"/research/{run_id}")

    def trace(self, run_id: str) -> dict:
        return self._call("GET", f"/research/{run_id}/trace")

    def events(self, run_id: str, after: int = 0, max_seconds: float = 600) -> Iterator[dict]:
        """Yield events from the server-sent stream until the run ends (or the time limit)."""
        timeout = httpx.Timeout(10.0, read=max_seconds)
        try:
            with self._client(timeout) as client:
                with client.stream("GET", f"/research/{run_id}/events", params={"after": after}) as resp:
                    if resp.status_code != 200:
                        resp.read()
                        raise ApiError(f"Event stream failed: {resp.status_code} {_detail(resp)}")
                    for line in resp.iter_lines():
                        if line.startswith("data:"):
                            yield json.loads(line[5:])
        except httpx.ReadTimeout:
            return
        except httpx.HTTPError as exc:
            raise ApiError(f"Lost the event stream ({type(exc).__name__}).") from exc
