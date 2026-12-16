"""
Swiss Job Hunter MCP server — tool and prompt definitions.

Tools (what Claude can call):
    list_sources        which job boards exist and what each is good for
    search_jobs         scrape the boards live, store + deduplicate the results
    query_jobs          filter / sort the jobs stored so far
    get_job_details     full descriptions (fetched from the board on demand)
    save_cv / list_cvs / get_cv
                        manage named CV profiles
    match_jobs_to_cv    rank stored jobs against a CV by weighted skill overlap
    update_job          record Claude's fit assessment or the application status

Prompts (user-selectable templates in the client):
    find_jobs_for_my_cv, evaluate_fit, tailor_cv, cover_letter

Every tool and prompt acts for one user: the one whose bearer token
authenticated the request (HTTP), or MCP_USER (stdio). All job queries are
filtered by that user's id and all CV access goes through their own folder, so
one user can never see, change or match against another user's data. A job id
belonging to someone else behaves exactly like an id that does not exist.
"""
from __future__ import annotations

import functools
import inspect
import logging
from datetime import timedelta
from typing import Annotated, Any, Callable, Literal, Optional, TypeVar

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from sqlalchemy import func, or_

from . import __version__, legal, pipeline, users
from . import cv as cvstore
from .config import settings
from .db import Job, JobStatus, get_session, utcnow
from .matching import build_skills, extract_jd_requirements, find_skills, score_job
from .scrapers import ALL_SOURCES

log = logging.getLogger(__name__)

INSTRUCTIONS = """\
Swiss Job Hunter searches Swiss job boards (jobs.ch, jobscout24.ch, jobup.ch,
swissdevjobs.ch, züri.jobs, LinkedIn, eFinancialCareers, Michael Page, Indeed)
and matches the results against the user's CV.

Typical workflow:
1. search_jobs with a few role keywords (e.g. ["data engineer", "analytics engineer"])
   and a Swiss location. Results are stored locally and deduplicated across boards.
   A source that fails or times out is reported as such — say so, never present
   it as "no jobs found".
2. If the user attached a CV, extract its text and call save_cv once, so later
   calls can refer to it by name instead of resending it.
3. match_jobs_to_cv ranks stored jobs by weighted skill overlap. Pass `skills`:
   the candidate's key skills from the CV with weights (2.0 core, 1.5 solid,
   1.0 supporting) — this makes the ranking far more accurate.
4. For the promising matches, read get_job_details and judge the real fit
   yourself (seniority, domain, languages, location, work permit). Record your
   verdict with update_job(fit_score, fit_notes) so query_jobs can sort by it.
Always give the user the job URL for any job you recommend.
"""

mcp = MCPServer(
    name="swiss-job-hunter",
    title="Swiss Job Hunter",
    description="Search Swiss job boards and match the results against your CV.",
    instructions=INSTRUCTIONS,
    version=__version__,
    log_level=settings.log_level,
)

_READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
_SCRAPES = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
_WRITES_LOCAL = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)

StatusName = Literal[
    "new", "shortlisted", "applied", "interviewing", "offer", "rejected", "archived", "expired"
]
ExperienceLevel = Literal["internship", "entry", "associate", "mid_senior", "director", "executive"]


# ── helpers ───────────────────────────────────────────────────────────────────

_F = TypeVar("_F", bound=Callable[..., Any])


def _anticipated(fn: _F) -> _F:
    """
    Report ValueErrors (bad arguments, unknown CV or job) to Claude verbatim.

    The SDK hides the text of any exception other than ToolError, leaving only
    "Error executing tool" — useless for Claude to correct its call.
    """
    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return await fn(*args, **kwargs)
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
        return async_wrapper  # type: ignore[return-value]

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
    return wrapper  # type: ignore[return-value]


def _uid(ctx: Context) -> int:
    try:
        user_id = users.current_user_id(ctx)
    except PermissionError as exc:
        raise ToolError(str(exc)) from exc
    if legal.needs_acceptance(user_id):
        raise ToolError(legal.acceptance_message(user_id))
    return user_id


def _user_jobs(session: Any, user_id: int) -> Any:
    """The only way this module queries jobs: always scoped to one user."""
    return session.query(Job).filter(Job.user_id == user_id)


def _get_job(session: Any, user_id: int, job_id: int) -> Optional[Job]:
    return _user_jobs(session, user_id).filter(Job.id == job_id).first()


def _job_summary(job: Job) -> dict[str, Any]:
    return {
        "id": job.id,
        "title": job.title,
        "company": job.company,
        "location": job.location,
        "source": job.source,
        "url": job.url,
        "posted": job.posted_at.date().isoformat() if job.posted_at else None,
        "salary": job.salary_raw,
        "employment_type": job.employment_type,
        "status": job.status,
        "has_description": len(job.description or "") >= 200,
        "keyword_score": job.keyword_score,
        "fit_score": job.fit_score,
    }


def _filtered_query(
    session: Any,
    user_id: int,
    text: Optional[str] = None,
    sources: Optional[list[str]] = None,
    location: Optional[str] = None,
    statuses: Optional[list[str]] = None,
    posted_within_days: Optional[int] = None,
    include_closed: bool = False,
) -> Any:
    q = _user_jobs(session, user_id)
    if text:
        for word in text.split():
            like = f"%{word}%"
            q = q.filter(or_(Job.title.ilike(like), Job.company.ilike(like),
                             Job.description.ilike(like)))
    if sources:
        q = q.filter(Job.source.in_(pipeline.validate_sources(sources)))
    if location:
        q = q.filter(Job.location.ilike(f"%{location}%"))
    if statuses:
        q = q.filter(Job.status.in_(statuses))
    elif not include_closed:
        q = q.filter(Job.status.notin_([JobStatus.ARCHIVED.value, JobStatus.EXPIRED.value,
                                        JobStatus.REJECTED.value]))
    if posted_within_days:
        cutoff = utcnow() - timedelta(days=posted_within_days)
        # Boards without a posting date: fall back to when we first saw the job.
        q = q.filter(func.coalesce(Job.posted_at, Job.first_seen_at) >= cutoff)
    return q


def _progress(ctx: Context, total: int) -> pipeline.Progress:
    """Forward pipeline messages to the client as MCP progress notifications."""
    done = 0

    async def report(message: str) -> None:
        nonlocal done
        done += 1
        try:
            await ctx.report_progress(done, total, message)
        except Exception:  # progress is best-effort; never fail the call over it
            pass
    return report


def _budget(requested: Optional[int]) -> int:
    return max(5, min(requested or settings.search_time_budget_seconds, 600))


# ── tools ─────────────────────────────────────────────────────────────────────

@mcp.tool(annotations=_READ_ONLY)
@_anticipated
def list_sources() -> dict[str, Any]:  # not personal: needs no user
    """List the supported job boards with a short note on each (coverage, speed, quirks)."""
    return {"sources": [{"name": s, "about": pipeline.SOURCE_INFO[s]} for s in ALL_SOURCES]}


@mcp.tool(annotations=_SCRAPES)
@_anticipated
async def search_jobs(
    keywords: Annotated[list[str], Field(
        min_length=1, max_length=5,
        description="Role titles or keywords to search, e.g. ['python developer', 'backend engineer']. "
                    "Each keyword is a separate search on every source.")],
    ctx: Context,
    location: Annotated[Optional[str], Field(
        description="Swiss city or region, e.g. 'Zürich', 'Basel', 'Genève'. "
                    "Empty string or 'Switzerland' searches the whole country. Defaults to the server's DEFAULT_LOCATION.")] = None,
    sources: Annotated[Optional[list[str]], Field(
        description="Job boards to search (see list_sources). Default: all except "
                    "retired ones (indeed.ch).")] = None,
    max_pages: Annotated[int, Field(
        ge=1, le=10, description="Result pages per source and keyword (about 10–25 jobs per page).")] = 1,
    time_budget_seconds: Annotated[Optional[int], Field(
        ge=5, le=600,
        description="Stop sources still running after this many seconds (their results so far "
                    "are kept). Defaults to the server setting.")] = None,
    linkedin_posted_within: Annotated[Literal["24h", "7d", "30d"], Field(
        description="LinkedIn only: how recently the job was posted.")] = "7d",
    linkedin_experience_levels: Annotated[Optional[list[ExperienceLevel]], Field(
        description="LinkedIn only: experience levels to include. "
                    "Default: associate and mid_senior.")] = None,
    result_limit: Annotated[int, Field(ge=1, le=200, description="Max jobs listed in the reply.")] = 50,
) -> dict[str, Any]:
    """
    Search Swiss job boards live and store the results.

    Jobs are deduplicated across boards (same title + company + location) and
    kept in the local database, so they can be queried, matched against a CV
    and tracked later. Descriptions are often missing at this stage (most
    boards only show them on the detail page): use get_job_details or
    match_jobs_to_cv, which fetch them on demand.
    """
    location = settings.default_location if location is None else location.strip()
    source_list = pipeline.validate_sources(sources)
    max_pages = min(max_pages, settings.scraper_max_pages)
    keywords = [k.strip() for k in keywords if k.strip()]
    if not keywords:
        raise ValueError("Provide at least one non-empty keyword.")
    levels = ",".join(pipeline.LINKEDIN_EXPERIENCE_LEVELS[lvl]
                      for lvl in linkedin_experience_levels or ["associate", "mid_senior"])

    user_id = _uid(ctx)
    progress = _progress(ctx, len(keywords) * len(source_list))
    outcome = await pipeline.search(
        user_id=user_id,
        keywords=keywords,
        location=location,
        sources=source_list,
        max_pages=max_pages,
        time_budget=_budget(time_budget_seconds),
        linkedin_time_range=pipeline.LINKEDIN_TIME_RANGES[linkedin_posted_within],
        linkedin_experience_level=levels,
        progress=progress,
    )

    with get_session() as session:
        jobs = {j.id: j for j in _user_jobs(session, user_id).filter(Job.id.in_(outcome.job_ids)).all()}
    listed = [jobs[i] for i in outcome.job_ids if i in jobs][:result_limit]

    failed = [r for r in outcome.reports if r.status == "failed"]
    notes = []
    if failed:
        notes.append("Some sources failed — tell the user which ones; their jobs are missing, not absent.")
    if outcome.timed_out:
        notes.append("Time budget reached: some sources were stopped early (results so far kept). "
                     "Search fewer sources/keywords, or raise time_budget_seconds.")
    if len(outcome.job_ids) > result_limit:
        notes.append(f"Only the first {result_limit} of {len(outcome.job_ids)} jobs are listed; "
                     "use query_jobs to see the rest.")

    return {
        "location": location or "Switzerland",
        "total_found": len(outcome.job_ids),
        "new": len(outcome.new_ids),
        "sources": [
            {k: v for k, v in vars(r).items() if v is not None} for r in outcome.reports
        ],
        "notes": notes,
        "jobs": [{**_job_summary(j), "is_new": j.id in outcome.new_ids} for j in listed],
    }


@mcp.tool(annotations=_READ_ONLY)
@_anticipated
def query_jobs(
    ctx: Context,
    text: Annotated[Optional[str], Field(
        description="Words that must all appear in the title, company or description.")] = None,
    sources: Annotated[Optional[list[str]], Field(description="Only these job boards.")] = None,
    location: Annotated[Optional[str], Field(description="Location substring, e.g. 'Zürich'.")] = None,
    statuses: Annotated[Optional[list[StatusName]], Field(
        description="Only these statuses. Default: everything except archived, expired and rejected.")] = None,
    posted_within_days: Annotated[Optional[int], Field(
        ge=1, description="Only jobs posted (or first seen) in the last N days.")] = None,
    min_keyword_score: Annotated[Optional[float], Field(ge=0, le=1)] = None,
    min_fit_score: Annotated[Optional[float], Field(ge=0, le=1)] = None,
    sort_by: Annotated[Literal["newest", "keyword_score", "fit_score", "company"], Field(
        description="newest = by posting date, falling back to first-seen date.")] = "newest",
    limit: Annotated[int, Field(ge=1, le=200)] = 25,
    offset: Annotated[int, Field(ge=0)] = 0,
) -> dict[str, Any]:
    """Filter and sort the jobs stored by earlier searches (no scraping)."""
    with get_session() as session:
        q = _filtered_query(session, _uid(ctx), text, sources, location, statuses, posted_within_days)
        if min_keyword_score is not None:
            q = q.filter(Job.keyword_score >= min_keyword_score)
        if min_fit_score is not None:
            q = q.filter(Job.fit_score >= min_fit_score)
        order = {
            "newest": func.coalesce(Job.posted_at, Job.first_seen_at).desc(),
            "keyword_score": Job.keyword_score.desc().nulls_last(),
            "fit_score": Job.fit_score.desc().nulls_last(),
            "company": Job.company.asc(),
        }[sort_by]
        total = q.count()
        jobs = q.order_by(order, Job.id.desc()).offset(offset).limit(limit).all()
        return {"total": total, "offset": offset, "jobs": [_job_summary(j) for j in jobs]}


@mcp.tool(annotations=_SCRAPES)
@_anticipated
async def get_job_details(
    job_ids: Annotated[list[int], Field(min_length=1, max_length=20)],
    ctx: Context,
    fetch_missing: Annotated[bool, Field(
        description="Fetch the full description from the job board when only a stub is stored.")] = True,
    requirements_only: Annotated[bool, Field(
        description="Return only the requirements/responsibilities sections (drops company "
                    "boilerplate and benefits) to save context.")] = False,
    max_chars: Annotated[int, Field(ge=500, le=30000, description="Truncate each description.")] = 8000,
) -> dict[str, Any]:
    """
    Full details of stored jobs, including the job description.

    Descriptions missing from the search results are fetched from the board's
    detail page. A vacancy the board reports as gone is marked 'expired'.
    """
    user_id = _uid(ctx)
    fetch_results: dict[int, str] = {}
    if fetch_missing:
        progress = _progress(ctx, len(job_ids))
        fetch_results = await pipeline.fetch_details(
            user_id, job_ids, time_budget=_budget(None), progress=progress
        )

    with get_session() as session:
        found = {j.id: j for j in _user_jobs(session, user_id).filter(Job.id.in_(job_ids)).all()}
    jobs = []
    for job_id in job_ids:
        job = found.get(job_id)
        if job is None:
            jobs.append({"id": job_id, "error": "No stored job with this id."})
            continue
        description = job.description or ""
        if requirements_only and description:
            description = extract_jd_requirements(description)
        truncated = len(description) > max_chars
        jobs.append({
            **_job_summary(job),
            "search_keyword": job.search_keyword,
            "first_seen": job.first_seen_at.date().isoformat() if job.first_seen_at else None,
            "keyword_notes": job.keyword_notes,
            "fit_notes": job.fit_notes,
            "scored_cv": job.scored_cv,
            "description_fetch": fetch_results.get(job_id),
            "description": description[:max_chars] + ("\n[…truncated]" if truncated else ""),
        })
    return {"jobs": jobs}


@mcp.tool(annotations=_WRITES_LOCAL)
@_anticipated
def save_cv(
    ctx: Context,
    text: Annotated[str, Field(description="The full CV as plain text (extract it from an attached file).")],
    name: Annotated[str, Field(
        description="Profile name, e.g. 'default', 'backend', 'data'. Use separate profiles when the "
                    "user targets different directions with different CVs.")] = cvstore.DEFAULT_CV_NAME,
) -> dict[str, Any]:
    """Save (or replace) a CV profile so other tools can refer to it by name."""
    info = cvstore.save_cv(_uid(ctx), text, name)
    return {"saved": vars(info)}


@mcp.tool(annotations=_READ_ONLY)
@_anticipated
def list_cvs(ctx: Context) -> dict[str, Any]:
    """List saved CV profiles."""
    return {"cvs": [vars(i) for i in cvstore.list_cvs(_uid(ctx))]}


@mcp.tool(annotations=_READ_ONLY)
@_anticipated
def get_cv(ctx: Context, name: str = cvstore.DEFAULT_CV_NAME) -> dict[str, Any]:
    """Return the text of a saved CV profile."""
    name, text = cvstore.load_cv(_uid(ctx), name)
    return {"name": name, "text": text}


@mcp.tool(annotations=_SCRAPES)
@_anticipated
async def match_jobs_to_cv(
    ctx: Context,
    cv_name: Annotated[Optional[str], Field(
        description="Saved CV profile to match against (default: 'default').")] = None,
    cv_text: Annotated[Optional[str], Field(
        description="Or the CV text itself, if it has not been saved.")] = None,
    skills: Annotated[Optional[list[dict[str, Any]]], Field(
        description="Strongly recommended: the candidate's key skills from the CV as "
                    "[{\"keyword\": \"kubernetes\", \"weight\": 2.0}, …] — weight 2.0 core, "
                    "1.5 solid, 1.0 supporting. Use terms as they would appear in job ads; "
                    "include tools, domains, certifications and spoken languages.")] = None,
    job_ids: Annotated[Optional[list[int]], Field(
        description="Match these jobs. Otherwise the filters below select the jobs.")] = None,
    text: Annotated[Optional[str], Field(description="Filter: words in title/company/description.")] = None,
    sources: Annotated[Optional[list[str]], Field(description="Filter: job boards.")] = None,
    location: Annotated[Optional[str], Field(description="Filter: location substring.")] = None,
    posted_within_days: Annotated[Optional[int], Field(ge=1, description="Filter: recency.")] = None,
    candidates: Annotated[int, Field(
        ge=1, le=300, description="Max jobs (newest first) to consider when filtering.")] = 100,
    fetch_missing_descriptions: Annotated[bool, Field(
        description="Fetch full descriptions for the best title-level candidates that only have "
                    "a stub, so their score is based on the actual job ad.")] = True,
    max_fetch: Annotated[int, Field(ge=0, le=40, description="Cap on descriptions fetched.")] = 15,
    limit: Annotated[int, Field(ge=1, le=100, description="Ranked jobs to return.")] = 15,
    save_scores: Annotated[bool, Field(
        description="Store the scores (description-based ones only) on the jobs, for query_jobs.")] = True,
) -> dict[str, Any]:
    """
    Rank stored jobs against a CV by weighted skill overlap.

    Returns each job's score (share of the job's required skills that the CV
    covers), matched and missing skills, required spoken languages and a short
    requirements excerpt. This is a fast pre-filter: read the top jobs with
    get_job_details and judge the real fit yourself before recommending them.
    """
    user_id = _uid(ctx)
    name, text_of_cv = cvstore.resolve_cv(user_id, cv_text, cv_name)
    skill_set = build_skills(skills)
    cv_skills = find_skills(text_of_cv, skill_set)
    if skills:  # the caller extracted these from the CV, so the CV has them
        cv_skills.update({str(s.get("keyword", "")).strip().lower(): 1.0
                          for s in skills if str(s.get("keyword", "")).strip()})

    with get_session() as session:
        if job_ids:
            jobs = _user_jobs(session, user_id).filter(Job.id.in_(job_ids)).all()
        else:
            q = _filtered_query(session, user_id, text, sources, location, None, posted_within_days)
            jobs = (q.order_by(func.coalesce(Job.posted_at, Job.first_seen_at).desc())
                    .limit(candidates).all())
    if not jobs:
        return {"cv": name or "(inline)", "ranked": [], "notes": [
            "No stored jobs match — run search_jobs first."]}

    def rank() -> list[tuple[Job, Any]]:
        scored = [(j, score_job(cv_skills, j.title, j.description, skill_set)) for j in jobs]
        return sorted(scored, key=lambda p: (p[1].basis == "description", p[1].score), reverse=True)

    ranked = rank()
    fetched = 0
    if fetch_missing_descriptions and max_fetch:
        # Stubs are scored on the title: fetch the most promising ones first.
        stubs = sorted((p for p in ranked if pipeline.needs_details(p[0])),
                       key=lambda p: p[1].score, reverse=True)[:max_fetch]
        if stubs:
            progress = _progress(ctx, len(stubs))
            results = await pipeline.fetch_details(
                user_id, [j.id for j, _ in stubs], time_budget=_budget(None), progress=progress)
            fetched = sum(1 for r in results.values() if r == "fetched")
            with get_session() as session:
                jobs = _user_jobs(session, user_id).filter(Job.id.in_([j.id for j in jobs])).all()
            jobs = [j for j in jobs if j.status != JobStatus.EXPIRED.value]
            ranked = rank()

    if save_scores:
        with get_session() as session:
            for job, result in ranked:
                if result.basis != "description":
                    continue  # a title-only score is too rough to sort stored jobs by
                row = _get_job(session, user_id, job.id)
                if row is not None:
                    row.keyword_score = result.score
                    row.keyword_notes = result.explanation
                    row.scored_cv = name

    title_only = sum(1 for _, r in ranked if r.basis == "title")
    notes = [f"Fetched {fetched} missing description(s)."] if fetched else []
    if title_only:
        notes.append(f"{title_only} job(s) were scored on the title only (no description); "
                     "treat those scores as rough.")
    if not skills:
        notes.append("No `skills` given: only the built-in vocabulary was used. Pass the CV's key "
                     "skills with weights for a more accurate ranking.")

    return {
        "cv": name or "(inline)",
        "cv_skills_detected": sorted(cv_skills),
        "considered": len(ranked),
        "notes": notes,
        "ranked": [
            {
                **_job_summary(job),
                "keyword_score": result.score,
                "scored_on": result.basis,
                "matched_skills": result.matched_skills,
                "missing_skills": result.missing_skills,
                "languages_required": result.languages_required,
                "excerpt": extract_jd_requirements(job.description or "")[:400] or None,
            }
            for job, result in ranked[:limit]
        ],
    }


@mcp.tool(annotations=_WRITES_LOCAL)
@_anticipated
def update_job(
    job_id: int,
    ctx: Context,
    status: Annotated[Optional[StatusName], Field(
        description="Pipeline status, e.g. 'shortlisted', 'applied', 'archived'.")] = None,
    fit_score: Annotated[Optional[float], Field(
        ge=0, le=1, description="Your overall fit assessment for this job, 0–1.")] = None,
    fit_notes: Annotated[Optional[str], Field(
        description="Short reasoning: strengths, gaps, deal-breakers.")] = None,
    cv_name: Annotated[Optional[str], Field(
        description="The CV profile the assessment refers to.")] = None,
) -> dict[str, Any]:
    """Record your fit assessment of a job and/or change its status."""
    with get_session() as session:
        job = _get_job(session, _uid(ctx), job_id)
        if job is None:
            raise ValueError(f"No stored job with id {job_id}.")
        if status is not None:
            job.status = status
        if fit_score is not None:
            job.fit_score = round(fit_score, 3)
        if fit_notes is not None:
            job.fit_notes = fit_notes
        if cv_name is not None:
            job.scored_cv = cvstore.normalize_name(cv_name)
        session.flush()
        return {"updated": _job_summary(job)}


# ── prompts ───────────────────────────────────────────────────────────────────
# The scoring, tailoring and cover-letter instructions of the original
# LLM-driven pipeline, now carried out by Claude itself.

def _job_and_cv(ctx: Context, job_id: int, cv_name: Optional[str]) -> tuple[Job, str, str]:
    user_id = _uid(ctx)
    with get_session() as session:
        job = _get_job(session, user_id, job_id)
    if job is None:
        raise ValueError(f"No stored job with id {job_id}.")
    name, text = cvstore.load_cv(user_id, cv_name)
    return job, name, text


def _job_block(job: Job, requirements_only: bool = False, limit: int = 8000) -> str:
    description = job.description or ""
    if requirements_only:
        description = extract_jd_requirements(description)
    if len(description) < 200:
        description += ("\n\n(Only a stub is stored — call get_job_details for job "
                        f"{job.id} to fetch the full description first.)")
    return (f"Title: {job.title}\nCompany: {job.company}\nLocation: {job.location}\n"
            f"URL: {job.url}\n\n{description[:limit]}")


@mcp.prompt(title="Find jobs for my CV")
@_anticipated
def find_jobs_for_my_cv(roles: str, location: str = "Zürich", cv_name: str = "default") -> str:
    """Run the full search → match → assess workflow for the given roles."""
    return f"""Find the best-matching open positions for me.

Roles I'm interested in: {roles}
Location: {location}
CV: the saved profile "{cv_name}" (if it does not exist yet and I attached a CV, save it with save_cv first).

Steps:
1. search_jobs for these roles (a few keyword variants, in English and, where common, German/French).
2. match_jobs_to_cv with my CV, passing my key skills with weights.
3. For the top ~8, read get_job_details and assess the real fit: required vs. my experience,
   seniority, domain, required languages, location/commute and anything that rules me out.
4. Record each assessment with update_job (fit_score 0–1 and short fit_notes).
5. Report a ranked shortlist: title, company, location, link, score and 1–2 lines on why —
   plus which sources failed, if any."""


@mcp.prompt(title="Evaluate fit")
@_anticipated
def evaluate_fit(job_id: int, ctx: Context, cv_name: str = "default") -> str:
    """Assess how well the CV fits one stored job, like a technical recruiter."""
    job, name, cv_text = _job_and_cv(ctx, job_id, cv_name)
    return f"""Act as an expert recruiter evaluating a candidate for a job in Switzerland.

## Candidate CV ({name})
{cv_text}

## Job (id {job.id})
{_job_block(job)}

Evaluate the candidate's fit. Give:
- score: 0.0–1.0
- matched_skills and missing_skills
- a 2–3 sentence assessment focusing on technical fit and role alignment, including
  seniority, required languages and any hard requirements the candidate does not meet.

Then save it with update_job(job_id={job.id}, fit_score=…, fit_notes=…, cv_name="{name}")."""


@mcp.prompt(title="Tailor CV")
@_anticipated
def tailor_cv(job_id: int, ctx: Context, cv_name: str = "default") -> str:
    """Concrete CV rewrite suggestions (ATS-optimised) for one stored job."""
    job, name, cv_text = _job_and_cv(ctx, job_id, cv_name)
    return f"""Act as an expert resume coach specialising in ATS optimisation for Swiss jobs.
Give concrete, actionable rewrites — not vague advice.

Tailor the candidate's CV for the job below.

## Job: {job.title} at {job.company}
{_job_block(job, requirements_only=True, limit=5000)}

## Candidate CV ({name})
{cv_text[:8000]}

Provide:
1. missing_keywords: keywords from the job ad that are absent from the CV but that the
   candidate plausibly has.
2. suggestions: the 3–6 most impactful changes, each with
   - section: which CV section / experience entry
   - original: the exact original bullet or phrase
   - rewrite: the improved version that naturally incorporates the job's keywords
   - reason: which job requirement it addresses

Rules: do NOT invent experience or skills the candidate doesn't have."""


@mcp.prompt(title="Cover letter")
@_anticipated
def cover_letter(job_id: int, ctx: Context, cv_name: str = "default", language: str = "en") -> str:
    """Write a personalised cover letter for one stored job (language: en, de or fr)."""
    job, name, cv_text = _job_and_cv(ctx, job_id, cv_name)
    lang = {"de": "German", "fr": "French"}.get(language.lower(), "English")
    return f"""Act as an expert career coach writing a cover letter for a job application in Switzerland.

## Candidate CV ({name})
{cv_text[:4000]}

## Target job
{_job_block(job, limit=3000)}

Write a compelling, personalised cover letter in {lang} that:
1. Opens with a strong hook referencing the specific role and company
2. Highlights 2–3 of the most relevant, quantified achievements from the CV that directly
   address the job's requirements
3. Shows genuine interest in the company/role (mention something specific from the ad)
4. Mentions Swiss work authorisation only if the CV states it
5. Closes with a clear call to action
6. Is concise: 3–4 paragraphs, max 400 words, professional but warm — not template-sounding

Plain text, no headers, no bullet points; include a salutation and sign-off using the
candidate's name from the CV."""
