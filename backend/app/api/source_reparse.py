"""/api/sources: reparse jobs and the rule re-run over the rows they rewrote (ADR-0050
row 7). Router only."""

from typing import Literal

from fastapi import APIRouter, Request, status
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from app.alerts.fallback import SourceFallbacks
from app.api.access import AdminUser, client_ip
from app.detect.reparse_rules import ReparseRules, RuleFailure
from app.ingest.reparse import ReparseJob, ReparseJobs
from app.ingest.sources import SourceConfig
from app.templates.registry import TemplateRegistry

router = APIRouter(tags=["sources"])


JobState = Literal["running", "done", "failed", "interrupted"]


RulesState = Literal["running", "done", "partial", "failed", "interrupted"]


class ReparseRuleFailedOut(BaseModel):
    rule_id: str
    title: str
    error: str


class ReparseLastOut(BaseModel):
    """A source's latest reparse job, on the source list (administrators only)."""

    job_id: str
    state: JobState
    finished_at: str | None
    rows_rewritten: int
    time_min: str | None
    time_max: str | None
    rules_state: RulesState | None
    rules_run_at: str | None
    rules_finished_at: str | None
    rules_count: int
    rules_matched: int
    rules_items: int
    rules_error: str | None
    rules_failed: list[ReparseRuleFailedOut]  # when partial: the rules to run again
    # The rule re-run is offered or was started: a done job, or a stopped one that rewrote
    # the last waiting rows (no later reparse would take its events over).
    rules_ready: bool = False


class ReparseJobOut(BaseModel):
    job_id: str
    template_id: str
    state: JobState
    started_at: str
    finished_at: str | None
    rows_found: int
    rows_rewritten: int
    files_rewritten: int
    time_min: str | None  # the reparsed rows' time range, for the rule re-run over it
    time_max: str | None
    error: str | None
    # The rule re-run over the rewritten rows (ADR-0050 row 7, slice 3b); None until started.
    rules_state: RulesState | None = None
    rules_run_at: str | None = None
    rules_finished_at: str | None = None
    rules_count: int = 0  # rules that ran
    rules_matched: int = 0
    rules_items: int = 0  # alert items raised or grown
    rules_error: str | None = None


class ReparseOut(BaseModel):
    source_id: str
    template_id: str | None
    template_available: bool
    pending: int  # template_missing rows in the source's retention window
    job: ReparseJobOut | None


def _reparse_offers(request: Request) -> dict[str, str]:
    """Sources with a cleared fallback whose template loads now: {source: template}."""
    fallbacks: SourceFallbacks | None = request.app.state.ingest.fallbacks
    if fallbacks is None:
        return {}
    templates: TemplateRegistry = request.app.state.templates
    return {
        sid: tid
        for sid, tid in fallbacks.reparse_offers().items()
        if templates.get(tid) is not None
    }


def _reparse(request: Request) -> ReparseJobs:
    jobs: ReparseJobs = request.app.state.reparse
    return jobs


def _latest_jobs(
    request: Request, sources: list[SourceConfig]
) -> tuple[dict[str, ReparseJob], dict[str, list[RuleFailure]], set[str]]:
    """Each listed source's latest reparse job (one indexed read), the rules a partial
    rule re-run could not run, and the jobs whose rule re-run is offered. Metadata only:
    the lake is never read here (the start checks it)."""
    jobs = _reparse(request).latest_for([s.source_id for s in sources])
    partial = [j.job_id for j in jobs.values() if j.rules_state == "partial"]
    reruns: ReparseRules = request.app.state.reparse_rules
    failed = reruns.failures(partial) if partial else {}
    return jobs, failed, reruns.ready(list(jobs.values()))


def _job_out(job: ReparseJob | None) -> ReparseJobOut | None:
    if job is None:
        return None
    return ReparseJobOut(
        job_id=job.job_id,
        template_id=job.template_id,
        state=job.state,
        started_at=job.started_at,
        finished_at=job.finished_at,
        rows_found=job.rows_found,
        rows_rewritten=job.rows_rewritten,
        files_rewritten=job.files_rewritten,
        time_min=job.time_min,
        time_max=job.time_max,
        error=job.error,
        rules_state=job.rules_state,
        rules_run_at=job.rules_run_at,
        rules_finished_at=job.rules_finished_at,
        rules_count=job.rules_count,
        rules_matched=job.rules_matched,
        rules_items=job.rules_items,
        rules_error=job.rules_error,
    )


def _last_out(
    job: ReparseJob | None, failed: dict[str, list[RuleFailure]], ready: set[str]
) -> ReparseLastOut | None:
    if job is None:
        return None
    return ReparseLastOut(
        job_id=job.job_id,
        state=job.state,
        finished_at=job.finished_at,
        rows_rewritten=job.rows_rewritten,
        time_min=job.time_min,
        time_max=job.time_max,
        rules_state=job.rules_state,
        rules_run_at=job.rules_run_at,
        rules_finished_at=job.rules_finished_at,
        rules_count=job.rules_count,
        rules_matched=job.rules_matched,
        rules_items=job.rules_items,
        rules_error=job.rules_error,
        rules_failed=[
            ReparseRuleFailedOut(rule_id=f.rule_id, title=f.title, error=f.error)
            for f in failed.get(job.job_id, [])
        ],
        rules_ready=job.job_id in ready,
    )


@router.get("/sources/{source_id}/reparse")
async def reparse_status(source_id: str, request: Request, _: AdminUser) -> ReparseOut:
    """Rows stored without the source's template, whether it loads now, and the latest
    reparse job (ADR-0050 row 7)."""
    st = await run_in_threadpool(_reparse(request).status, source_id)
    return ReparseOut(
        source_id=st.source_id,
        template_id=st.template_id,
        template_available=st.template_available,
        pending=st.pending,
        job=_job_out(st.job),
    )


@router.post("/sources/{source_id}/reparse", status_code=status.HTTP_202_ACCEPTED)
async def start_reparse(source_id: str, request: Request, user: AdminUser) -> ReparseJobOut:
    """Start reparsing the source's template_missing rows with its template, in the
    background. Audited as source.reparse at start (with the count) and at the end."""
    job = await run_in_threadpool(
        _reparse(request).start, source_id, user.user_id, client_ip(request)
    )
    out = _job_out(job)
    assert out is not None
    return out


@router.post("/sources/{source_id}/reparse/{job_id}/rules", status_code=status.HTTP_202_ACCEPTED)
async def run_reparse_rules(
    source_id: str, job_id: str, request: Request, user: AdminUser
) -> ReparseJobOut:
    """Run the enabled rules over the rows a reparse job rewrote, on that source only, in
    the background (ADR-0050 row 7): a done job, or a stopped one once nothing is left to
    reparse (409 "Reparse the remaining N events first" until then). Matches are normal
    rule matches and raise alert items under D200, marked late; each target of a schedule
    whose scheduled run would have alerted on them (not paused, its owner may read the
    source, its threshold met) gets one late-detection message (D241). Once per job; after
    a partial run or a stop, a start runs only the rules that did not complete. Audited as
    source.reparse_rules at start and end."""
    reruns: ReparseRules = request.app.state.reparse_rules
    job = await run_in_threadpool(reruns.start, source_id, job_id, user, client_ip(request))
    out = _job_out(job)
    assert out is not None
    return out
