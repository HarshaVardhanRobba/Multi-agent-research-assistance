"""Streamlit frontend for the multi-agent research assistant.

Ask a question, watch the agents work live, then read the cited report, the sources and the step-by-step trace.
All API calls happen server-side (api_client.py), so the bearer token never reaches the browser.
"""

from __future__ import annotations

import re
from typing import Optional

import streamlit as st

from api_client import ApiClient, ApiError

st.set_page_config(page_title="Research Assistant", page_icon=":mag:", layout="wide")

STATUS_LABEL = {
    "queued": ("Queued", "blue"),
    "planning": ("Planning", "blue"),
    "researching": ("Researching", "blue"),
    "writing": ("Writing", "blue"),
    "completed": ("Completed", "green"),
    "completed_partial": ("Completed (partial)", "orange"),
    "failed": ("Failed", "red"),
    "budget_exceeded": ("Stopped: cost ceiling", "orange"),
}
SQ_LABEL = {
    "completed": ":green[approved]",
    "insufficient": ":orange[not enough evidence]",
    "budget_stopped": ":orange[stopped by budget]",
    "needs_revision": ":blue[revising]",
    "in_progress": ":blue[researching]",
    "pending": ":gray[waiting]",
}
EXAMPLES = [
    "How do LangGraph checkpointers persist agent state?",
    "What are the trade-offs between Redis RDB snapshots and AOF persistence?",
    "How does retrieval-augmented generation reduce hallucinations in large language models?",
]


def make_client() -> ApiClient:
    return ApiClient()


client = make_client()
if "recent" not in st.session_state:
    st.session_state.recent = []  # [(run_id, question)]


# ── Helpers ──────────────────────────────────────────────────────────────


def describe(event: dict) -> Optional[str]:
    """One readable line per event."""
    kind, data = event["type"], event.get("data") or {}
    if kind == "run_queued":
        return "Queued"
    if kind == "run_started":
        return "Started"
    if kind == "run_resumed":
        return f"Resumed after an interruption (attempt {data.get('attempt')})"
    if kind == "planner_done":
        return f"Planner split the question into **{data.get('sub_questions')} sub-questions**"
    if kind == "select_done":
        if data.get("stopped"):
            return f"Research stopped by budget: {data['stopped']}"
        batch = data.get("sub_questions") or {}
        if not batch:
            return "Research finished, handing over to the writer"
        parts = [f"{sq}" + (" (revision)" if p > 1 else "") for sq, p in batch.items()]
        return "Researching in parallel: " + ", ".join(parts)
    if kind == "researcher_done":
        return f"Researchers done ({', '.join(data.get('sub_questions', []))}): **{data.get('findings', 0)} findings** kept"
    if kind == "supervisor_done":
        decisions = data.get("decisions") or {}
        return "Supervisor: " + ", ".join(f"{sq} {d}" for sq, d in decisions.items())
    if kind == "writer_done":
        note = " (fallback built from findings)" if data.get("fallback") else ""
        return f"Writer finished{note}: **{data.get('cited', 0)} citations**"
    if kind == "report_completed":
        return "Report ready"
    if kind == "run_failed":
        return f"Run failed: {data.get('error')}"
    return None


def linkify(markdown: str) -> str:
    """Make bare URLs clickable."""
    return re.sub(r"(?<![<(])(https?://[^\s)>\]]+)", r"<\1>", markdown)


def remember(run_id: str, question: str) -> None:
    recent = [r for r in st.session_state.recent if r[0] != run_id]
    st.session_state.recent = [(run_id, question)] + recent[:9]


def open_run(run_id: str) -> None:
    st.query_params["run"] = run_id


def watch(run_id: str) -> None:
    """Stream the run's events live until it ends."""
    with st.status("Working on it...", expanded=True) as status:
        failed = False
        try:
            for event in client.events(run_id):
                line = describe(event)
                if line:
                    status.write(line)
                    status.update(label=line.replace("**", ""))
                if event["type"] == "run_failed":
                    failed = True
                if event["type"] in ("report_completed", "run_failed"):
                    break
        except ApiError as exc:
            status.update(label=str(exc), state="error")
            return
        status.update(label="Run failed" if failed else "Report ready", state="error" if failed else "complete",
                      expanded=False)


# ── Sidebar ──────────────────────────────────────────────────────────────

with st.sidebar:
    st.title("Research Assistant")
    health = client.health()
    if health.get("status") == "ok":
        st.success("API connected", icon=":material/check_circle:")
        st.caption(
            f"Redis: {health.get('redis')} · LLM gateway: {'set' if health.get('llm_gateway') else 'missing'}"
            f" · GraphRAG: {'on' if health.get('graphrag') else 'off'}"
        )
    else:
        st.error(f"API not reachable at {client.base_url}", icon=":material/error:")

    if st.button("New question", width="stretch", type="primary"):
        st.query_params.clear()
        st.rerun()

    with st.expander("Budget for the next run"):
        st.caption("Limits can only be lowered below the server's settings.")
        max_sq = st.slider("Sub-questions", 1, 5, 5)
        max_searches = st.slider("Total web searches", 1, 15, 15)
        max_tokens = st.select_slider("Total tokens", options=[10_000, 25_000, 50_000, 100_000, 150_000], value=150_000)

    if st.session_state.recent:
        st.subheader("This session")
        for rid, q in st.session_state.recent:
            if st.button(q[:60] + ("..." if len(q) > 60 else ""), key=f"recent-{rid}", width="stretch"):
                open_run(rid)
                st.rerun()

    with st.form("open-run", border=False):
        typed = st.text_input("Open a run by id", placeholder="run_0123456789ab")
        if st.form_submit_button("Open") and typed.strip():
            open_run(typed.strip())
            st.rerun()


# ── Views ────────────────────────────────────────────────────────────────


def render_run(run_id: str) -> None:
    try:
        state = client.run(run_id)
    except ApiError as exc:
        st.error(str(exc))
        return
    remember(run_id, state["question"])

    if not state["finished"]:
        st.subheader(state["question"])
        watch(run_id)
        try:
            state = client.run(run_id)
        except ApiError as exc:
            st.error(str(exc))
            return
    try:
        trace = client.trace(run_id)
    except ApiError as exc:
        st.error(str(exc))
        return

    label, color = STATUS_LABEL.get(state["status"], (state["status"], "gray"))
    st.subheader(state["question"])
    st.markdown(f":{color}-badge[{label}] &nbsp; `{run_id}` &nbsp; attempts: {state['attempts']}")
    if state.get("error"):
        st.error(state["error"])

    b = state["budget"]
    cols = st.columns(6)
    cols[0].metric("Active time", f"{b['active_seconds']:.0f} s")
    cols[1].metric("Tokens", f"{b['tokens_used']:,}", help=f"cap {b['max_total_tokens']:,}")
    cols[2].metric("Cost", f"${b.get('gateway_cost_usd', b['cost_usd']):.4f}",
                   help=f"reported by the LLM gateway; ceiling ${b.get('max_run_cost_usd', 0):.2f}")
    cols[3].metric("Web searches", f"{b['searches_used']} / {b['max_total_searches']}")
    cols[4].metric("Findings", state["counts"]["findings"])
    report = state.get("report") or {}
    cols[5].metric("Citations", len(report.get("cited_ids", [])))
    if b.get("exceeded_reason"):
        st.warning(f"Research stopped early: {b['exceeded_reason']}")

    tab_report, tab_plan, tab_findings, tab_sources, tab_trace = st.tabs(
        ["Report", "Sub-questions", "Findings", "Sources", "Trace"]
    )

    with tab_report:
        if not report:
            st.info("No report for this run.")
        else:
            if report.get("fallback"):
                st.warning("The writer model was not used for this report; it lists the findings as collected.")
            st.markdown(linkify(report["markdown"]))
            st.download_button("Download report (Markdown)", report["markdown"], file_name=f"{run_id}.md",
                               mime="text/markdown")

    with tab_plan:
        plan = state.get("plan")
        if not plan:
            st.info("No plan yet.")
        else:
            st.markdown(f"**Objective:** {plan['objective_summary']}")
            decisions = trace.get("decisions", [])
            for sq in plan["sub_questions"]:
                status = state["sub_questions"].get(sq["id"], "pending")
                n = sum(1 for f in trace["findings"] if f["sub_question_id"] == sq["id"])
                with st.container(border=True):
                    st.markdown(f"**{sq['id']}** · {SQ_LABEL.get(status, status)} · {n} findings")
                    st.markdown(sq["question"])
                    st.caption("Searches: " + " · ".join(sq["search_queries"]))
                    for d in (d for d in decisions if d["sub_question_id"] == sq["id"]):
                        who = "code" if d["deterministic"] else "supervisor model"
                        extra = f" → new queries: {', '.join(d['refined_queries'])}" if d["refined_queries"] else ""
                        st.caption(f"Decision by {who}: **{d['decision']}**. {d['reasoning']}{extra}")

    with tab_findings:
        findings = trace.get("findings", [])
        if not findings:
            st.info("No findings.")
        else:
            st.dataframe(
                [{"id": f["finding_id"], "sub-question": f["sub_question_id"], "claim": f["claim"],
                  "quote": f["snippet"], "source": f["source_url"], "from": f["origin"]} for f in findings],
                width="stretch", hide_index=True,
                column_config={"source": st.column_config.LinkColumn("source")},
            )

    with tab_sources:
        sources = trace.get("sources", [])
        if not sources:
            st.info("No sources.")
        else:
            counts: dict[str, int] = {}
            for s in sources:
                counts[s["status"]] = counts.get(s["status"], 0) + 1
            st.caption(" · ".join(f"{k}: {v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1])))
            st.dataframe(
                [{"status": s["status"], "sub-question": s["sub_question_id"], "domain": s["domain"],
                  "title": s["title"], "url": s["canonical_url"], "http": s["http_status"], "chars": s["chars"],
                  "detail": s["detail"]} for s in sources],
                width="stretch", hide_index=True,
                column_config={"url": st.column_config.LinkColumn("url")},
            )

    with tab_trace:
        steps = trace.get("steps", [])
        st.dataframe(
            [{"step": s["step"], "node": s["node"], "seconds": round(s["latency_ms"] / 1000, 2),
              "tokens in": s["input_tokens"], "tokens out": s["output_tokens"], "cost $": round(s["cost_usd"], 5),
              "tool calls": len(s["tool_calls"]), "error": s["error"] or ""} for s in steps],
            width="stretch", hide_index=True,
        )
        for s in steps:
            if s["node"] == "select" and not s["error"]:
                continue
            with st.expander(f"Step {s['step']}: {s['node']} ({s['latency_ms'] / 1000:.1f} s)"):
                st.json({"input": s["input"], "output": s["output"], "error": s["error"]}, expanded=1)
                if s["tool_calls"]:
                    st.dataframe(s["tool_calls"], width="stretch", hide_index=True)


def render_form() -> None:
    st.header("Ask a research question")
    st.caption(
        "Agents plan the question, search the web (and the GraphRAG paper index when it is on), keep only claims "
        "whose quotes are really on the page, and write a report where every claim is cited."
    )
    with st.form("ask"):
        question = st.text_area("Question", height=100, placeholder=EXAMPLES[0], max_chars=2000)
        submitted = st.form_submit_button("Start research", type="primary")
    st.caption("Examples: " + " · ".join(f"*{e}*" for e in EXAMPLES))

    if submitted:
        question = question.strip()
        if len(question) < 10:
            st.warning("Please write a question of at least 10 characters.")
            return
        overrides = {k: v for k, v in {
            "max_sub_questions": max_sq if max_sq < 5 else None,
            "max_total_searches": max_searches if max_searches < 15 else None,
            "max_total_tokens": max_tokens if max_tokens < 150_000 else None,
        }.items() if v is not None}
        try:
            started = client.start(question, overrides or None)
        except ApiError as exc:
            st.error(str(exc))
            return
        remember(started["run_id"], question)
        open_run(started["run_id"])
        st.rerun()


run_param = st.query_params.get("run")
if run_param:
    render_run(run_param)
else:
    render_form()
