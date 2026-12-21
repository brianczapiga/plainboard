"""Optional workflow_run deliveries on signed GitHub and Gitea issue sources."""

from __future__ import annotations

import json
import re

from sqlalchemy.ext.asyncio import AsyncSession

from ..models import IssueSource, Signal
from . import issues, signals


def is_pipeline(signal: Signal) -> bool:
    # The category can be changed by rules or by a person.
    return signal.key_id is None and (signal.dedupe_key or "").startswith(signals.WORKFLOW_PREFIX)


def _label(value: object) -> str:
    return " ".join(value.split())[:80] if isinstance(value, str) else ""


async def receive(session: AsyncSession, source: IssueSource, body: bytes) -> None:
    """Report a failed run, leaving checks already covered by a PR on that PR."""
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return
    if not isinstance(payload, dict) or payload.get("action") != "completed":
        return
    repo, run = payload.get("repository"), payload.get("workflow_run")
    if not isinstance(repo, dict) or not isinstance(repo.get("full_name"), str) or repo["full_name"].casefold() != source.repo.casefold():
        return
    if not isinstance(run, dict) or run.get("status") != "completed" or run.get("conclusion") not in ("failure", "timed_out", "startup_failure"):
        return
    if source.pulls and (payload.get("pull_request") or run.get("pull_requests") or _label(run.get("event")).startswith("pull_request")):
        return
    run_id = run.get("id")
    if type(run_id) is not int or run_id <= 0:
        return
    if source.kind == "gitea" and source.base_url not in await issues.trusted_bases(session):
        return

    workflow = payload.get("workflow")
    name = _label(run.get("name")) or (_label(workflow.get("name")) if isinstance(workflow, dict) else "") or "Workflow"
    branch = _label(run.get("head_branch"))
    sha = _label(run.get("head_sha"))
    commit = f" at `{sha[:12]}`" if re.fullmatch("[a-fA-F0-9]{7,64}", sha) else ""
    url = f"{source.base_url or 'https://github.com'}/{source.repo}/actions/runs/{run_id}"
    title = f"{source.repo} · {name} failed" + (f" on {branch}" if branch else "")
    await signals.add(session, source.project_id, signals.SignalIn(
        title=title, text=f"[Open run {run_id}]({url}){commit} ({run['conclusion']})",
        source=f"{source.kind}:{source.repo}", category="pipeline", severity="error",
        dedupe_key=f"{signals.WORKFLOW_PREFIX}{source.id}:{run_id}",
    ))
