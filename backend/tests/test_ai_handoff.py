"""AI answers that outrun their request: handed over to a poll, never cancelled."""
import asyncio
from unittest.mock import patch

import pytest

from app.services import ai_handoff


@pytest.fixture(autouse=True)
def no_wait():
    ai_handoff._jobs.clear()
    with patch.object(ai_handoff, "WAIT_SECONDS", 0.01):
        yield
    ai_handoff._jobs.clear()


async def _after(gate: asyncio.Event, result="<p>answer</p>"):
    await gate.wait()
    if isinstance(result, Exception):
        raise result
    return result


async def test_quick_answer_needs_no_poll():
    gate = asyncio.Event()
    gate.set()
    assert await ai_handoff.run_or_hand_over(1, _after(gate), name="t") == ("<p>answer</p>", "")
    assert ai_handoff._jobs == {}


async def test_slow_answer_is_collected_by_its_owner_only():
    gate = asyncio.Event()
    html, job_id = await ai_handoff.run_or_hand_over(1, _after(gate), name="t")
    assert html is None
    assert ai_handoff.collect(job_id, 1) is None
    with pytest.raises(ai_handoff.JobGone):
        ai_handoff.collect(job_id, 2)

    gate.set()
    await ai_handoff._jobs[job_id].task
    assert ai_handoff.collect(job_id, 1) == "<p>answer</p>"
    # A response lost on the way does not lose the answer.
    assert ai_handoff.collect(job_id, 1) == "<p>answer</p>"


async def test_failure_after_the_handover_is_gone():
    gate = asyncio.Event()
    _, job_id = await ai_handoff.run_or_hand_over(1, _after(gate, RuntimeError("x")), name="t")
    gate.set()
    await asyncio.wait({ai_handoff._jobs[job_id].task})
    with pytest.raises(ai_handoff.JobGone):
        ai_handoff.collect(job_id, 1)


async def test_old_answers_are_forgotten():
    gate = asyncio.Event()
    _, job_id = await ai_handoff.run_or_hand_over(1, _after(gate), name="t")
    gate.set()
    await ai_handoff._jobs[job_id].task
    await asyncio.sleep(0)
    ai_handoff._jobs[job_id].finished_at -= ai_handoff._KEEP_SECONDS + 1
    with pytest.raises(ai_handoff.JobGone):
        ai_handoff.collect(job_id, 1)


def test_unknown_job_answers_410(client):
    assert client.get("/htmx/ai-jobs/nope").status_code == 410
