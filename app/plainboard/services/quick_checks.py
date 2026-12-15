"""Match a train's contents to successful hand-over checks of the same command."""

import shlex

from plainboard_protocol import QUICK_CHECK_FOLDER
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Job, JobStatus, Landing, Repository
from . import flow_check as flow_check_service

NOT_AS_PUSHED = 97  # exit code: the clone is not on the commit that is handed over
QUICK_CHECK_TREES = QUICK_CHECK_FOLDER  # in the agent's folder: one worktree per repository for the quick check, kept between runs


def quick_check_script(folder: str, branch: str, head: str, command: str) -> str:
    """The quick check on exactly ``head``: where the agent has that commit checked out with nothing
    uncommitted (its clone or one of its worktrees: the build cache is warm there), else in a worktree
    of the agent's that stays (``QUICK_CHECK_TREES``): moved to that commit, what git ignores (the
    build folder) kept, so the next quick check builds incrementally. A fresh folder each time built
    everything anew, and a shared compile cache missed too (seen: 0 of 11 hits, 7 min per quick check).
    PlainBoard's sweep deletes its build folder after some idle hours like any other."""
    q = shlex.quote
    tree = q(f"{QUICK_CHECK_TREES}/{folder}")
    return "\n".join(
        [
            flow_check_service.QUICK_CHECK_MARK + folder,  # so its time can be measured (services/flow_check.py)
            f'kept="$PWD/"{tree}',
            f"cd {q(folder)} || exit {NOT_AS_PUSHED}",
            "where=$(git worktree list --porcelain 2>/dev/null | sed -n 's/^worktree //p' | while IFS= read -r tree; do",
            f'if [ "$(git -C "$tree" rev-parse HEAD 2>/dev/null)" = "{head}" ] && git -C "$tree" diff --quiet HEAD 2>/dev/null; then printf "%s" "$tree"; break; fi',
            "done)",
            'if [ -n "$where" ]; then',
            f'(\ncd "$where" || exit {NOT_AS_PUSHED}\n{command.strip()}\n)',
            "exit $?",
            "fi",
            f"git cat-file -e {head}^{{commit}} 2>/dev/null || git fetch -q origin {q(branch)} || exit {NOT_AS_PUSHED}",
            f'if ! {{ [ -e "$kept/.git" ] && git -C "$kept" checkout -q -f --detach {head} 2>/dev/null && git -C "$kept" clean -q -fd; }}; then',
            'rm -rf "$kept"; git worktree prune; mkdir -p "$(dirname "$kept")"',
            f'git worktree add -q -f --detach "$kept" {head} || exit {NOT_AS_PUSHED}',
            "fi",
            f'(\ncd "$kept" || exit {NOT_AS_PUSHED}\n{command.strip()}\n)',
            "exit $?",
        ]
    )


async def checked_heads(session: AsyncSession, repo: Repository, pick: list[Landing]) -> list[str] | None:
    command = repo.quick_check_command.strip()
    if not command or command == repo.check_command.strip():
        return None
    scripts = {quick_check_script(repo.name, m.branch, m.head_sha, command): m.head_sha for m in pick}
    passed = select(Job.command).where(Job.project_id == repo.project_id, Job.status == JobStatus.SUCCEEDED, Job.command.in_(list(scripts)))
    return [scripts[script] for script in await session.scalars(passed.distinct())]
