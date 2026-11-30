# Turn a writer draft (or, failing that, the raw findings) into a checked, cited report.

from __future__ import annotations

from typing import Optional

from models import Finding, Report, ReportDraft, ReportSection, RunState, SQStatus
from sources import reference_lines, uncited_sentences, validate_citations, weak_support_ids

_STATUS_NOTES = {
    SQStatus.INSUFFICIENT: "was researched but not enough evidence was found",
    SQStatus.BUDGET_STOPPED: "was not researched because a budget ran out",
    SQStatus.NEEDS_REVISION: "was due another research pass that did not happen",
    SQStatus.IN_PROGRESS: "was still being researched when the run stopped",
    SQStatus.PENDING: "was never researched",
}


def code_limitations(run: RunState) -> list[str]:
    """Limitations known from the run itself, so they appear even if the writer leaves them out."""
    notes: list[str] = []
    if run.plan is not None:
        for sq in run.plan.sub_questions:
            status = run.sq_status.get(sq.id, SQStatus.PENDING)
            if status is SQStatus.COMPLETED:
                continue
            notes.append(f'Sub-question {sq.id} ("{sq.question}") {_STATUS_NOTES[status]}.')
    if run.budget.exceeded_reason:
        notes.append(f"Research stopped early: {run.budget.exceeded_reason}.")
    return notes


def _merge(*lists: list[str]) -> list[str]:
    seen: dict[str, None] = {}
    for items in lists:
        for item in items:
            item = item.strip()
            if item:
                seen.setdefault(item, None)
    return list(seen)


def render_markdown(report: Report, findings: list[Finding]) -> str:
    lines = [f"# {report.title}", "", report.summary, ""]
    for section in report.sections:
        lines += [f"## {section.heading}", "", section.body, ""]
    if report.limitations:
        lines += ["## Limitations", ""] + [f"- {item}" for item in report.limitations] + [""]

    notes: list[str] = []
    if report.fallback:
        notes.append("This report was assembled from the findings without the writer model.")
    if report.stripped_ids:
        notes.append(f"Removed citations to unknown findings: {', '.join(report.stripped_ids)}.")
    if report.uncited_sentences:
        notes.append(f"{len(report.uncited_sentences)} sentence(s) make a claim without a citation:")
        notes += [f"  - {s}" for s in report.uncited_sentences]
    if report.weak_support_ids:
        notes.append(
            "Citations whose sentence shares few words with the finding (check them): "
            f"{', '.join(report.weak_support_ids)}."
        )
    if notes:
        lines += ["## Verification notes", ""] + [n if n.startswith("  ") else f"- {n}" for n in notes] + [""]

    refs = reference_lines(findings, report.cited_ids)
    if refs:
        lines += ["## References", ""] + [f"- {r}" for r in refs] + [""]
    return "\n".join(lines).rstrip() + "\n"


def build_report(draft: ReportDraft, run: RunState) -> Optional[Report]:
    """Check every citation against the run's findings. None if no valid citation survives."""
    valid = [f.finding_id for f in run.findings]
    cited: list[str] = []
    stripped: list[str] = []

    def clean(text: str) -> str:
        fixed, kept, gone = validate_citations(text, valid)
        cited.extend(i for i in kept if i not in cited)
        stripped.extend(i for i in gone if i not in stripped)
        return fixed

    summary = clean(draft.summary)
    sections = [ReportSection(heading=s.heading, body=clean(s.body)) for s in draft.sections]
    if not cited:
        return None

    bodies = "\n".join([summary] + [s.body for s in sections])
    report = Report(
        title=draft.title,
        summary=summary,
        sections=sections,
        limitations=_merge(draft.limitations, code_limitations(run)),
        cited_ids=cited,
        stripped_ids=stripped,
        uncited_sentences=[sentence for sec in sections for sentence in uncited_sentences(sec.body)],
        weak_support_ids=weak_support_ids(bodies, run.findings),
        fallback=False,
    )
    report.markdown = render_markdown(report, run.findings)
    return report


def fallback_report(run: RunState, reason: str) -> Report:
    """A plain report built from the findings with no model call. It says so."""
    by_sq: dict[str, list[Finding]] = {}
    for f in run.findings:
        by_sq.setdefault(f.sub_question_id, []).append(f)

    sections: list[ReportSection] = []
    questions = {sq.id: sq.question for sq in run.plan.sub_questions} if run.plan else {}
    for sq_id in list(questions) + [k for k in by_sq if k not in questions]:
        found = by_sq.get(sq_id, [])
        if not found:
            continue
        body = "\n".join(f'- {f.claim} [{f.finding_id}]\n  > "{f.snippet}"' for f in found)
        sections.append(ReportSection(heading=questions.get(sq_id, sq_id), body=body))
    if not sections:
        sections = [ReportSection(heading="Findings", body="No usable evidence was collected for this question.")]

    cited = [f.finding_id for f in run.findings]
    report = Report(
        title=f"Research notes: {run.question}",
        summary=(
            f"This report was assembled directly from the collected findings, without the writer model, "
            f"because {reason.rstrip('.')}. Each point below is a claim with its verbatim source quote."
        ),
        sections=sections,
        limitations=_merge(code_limitations(run), ["Findings are listed as collected; they were not synthesised."]),
        cited_ids=cited,
        fallback=True,
    )
    report.markdown = render_markdown(report, run.findings)
    return report
