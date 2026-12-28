"""AI answers that may take longer than one request is allowed to.

The proxies in front give a request about a minute (nginx 60 s, Cloudflare 100 s), a
slow model takes several. So the work runs as a background task and the request waits
for it only briefly: a quick answer goes straight back, a slow one is left for the page
to collect by polling ``/htmx/ai-jobs/{id}``.

Kept in memory, since Readfine runs as one process. A restart loses the running ones,
and the poll then says so.
"""
import asyncio
import secrets
import time
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

from app.utils.background import spawn_background

# How long the request itself waits. Most answers make it and skip the poll's delay.
WAIT_SECONDS = 20
# How long a finished answer waits for its poll.
_KEEP_SECONDS = 600


class JobGone(Exception):
    """No answer is coming: unknown job, someone else's, lost to a restart or failed."""


@dataclass
class _Job:
    user_id: int
    task: asyncio.Task
    finished_at: float | None = None


_jobs: dict[str, _Job] = {}


def _forget_old() -> None:
    cutoff = time.monotonic() - _KEEP_SECONDS
    for job_id in [k for k, j in _jobs.items()
                   if j.finished_at is not None and j.finished_at < cutoff]:
        del _jobs[job_id]


async def run_or_hand_over(
    user_id: int, work: Coroutine[Any, Any, str], *, name: str
) -> tuple[str | None, str]:
    """Start *work* and wait a moment for its HTML.

    Returns ``(html, "")`` when it is done in time, ``(None, job_id)`` when the page
    has to poll. An exception from work that ends in time is raised here.
    """
    _forget_old()
    task = spawn_background(work, name=name)
    # Not wait_for: that would cancel the task, and a paid model call with it.
    await asyncio.wait({task}, timeout=WAIT_SECONDS)
    if task.done():
        return task.result(), ""

    job_id = secrets.token_urlsafe(16)
    job = _Job(user_id=user_id, task=task)
    _jobs[job_id] = job

    def finished(_task: asyncio.Task) -> None:
        job.finished_at = time.monotonic()

    task.add_done_callback(finished)
    return None, job_id


def collect(job_id: str, user_id: int) -> str | None:
    """The HTML of a handed over job, None while it still runs. Raises JobGone."""
    _forget_old()
    job = _jobs.get(job_id)
    if job is None or job.user_id != user_id:
        raise JobGone
    if not job.task.done():
        return None
    # A failure was logged by spawn_background.
    if job.task.cancelled() or job.task.exception() is not None:
        raise JobGone
    return job.task.result()
