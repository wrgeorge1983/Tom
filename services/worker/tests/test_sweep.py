"""The sweep, which recovers jobs left on the active list by a dead worker,
against a real Redis."""

import asyncio

import pytest
import saq
from saq.queue.redis import RedisQueue
from saq.utils import now

pytestmark = pytest.mark.integration


async def noop(ctx):
    return "ok"


async def next_sweep(queue) -> list[str]:
    """Sweep once the previous sweep's lock has expired."""
    await asyncio.sleep(1.1)
    return await queue.sweep(lock=1, abort=0.1)


async def start(job: saq.Job) -> None:
    """What a worker does with a job it has just dequeued."""
    job.started = now()
    job.attempts += 1
    await job.update(status=saq.Status.ACTIVE)


async def test_job_being_started_is_left_alone(queue):
    await queue.enqueue("noop", retries=1)
    job = await queue.dequeue()

    assert await queue.sweep(lock=1, abort=0.1) == []

    await start(job)
    assert await next_sweep(queue) == []
    await job.refresh()
    assert job.status == saq.Status.ACTIVE
    assert job.error is None


async def test_saq_own_sweep_takes_a_job_being_started(redis_url, queue):
    """The behavior TomQueue exists to avoid. If this fails, SAQ has closed
    the gap and TomQueue's sweep can go."""
    saq_queue = RedisQueue.from_url(redis_url, name=queue.name)
    try:
        await saq_queue.enqueue("noop", retries=1)
        job = await saq_queue.dequeue()

        swept = await saq_queue.sweep(lock=1, abort=0.1)

        # Taken from the worker that is starting it, and queued to run again.
        assert swept == [job.id]
        await job.refresh()
        assert job.status == saq.Status.QUEUED
        assert job.error == "swept"
    finally:
        await saq_queue.disconnect()


async def test_job_whose_worker_died_before_starting_it_is_retried(queue):
    await queue.enqueue("noop", retries=2)
    job = await queue.dequeue()

    assert await queue.sweep(lock=1, abort=0.1) == []
    assert await next_sweep(queue) == [job.id]

    await job.refresh()
    assert job.status == saq.Status.QUEUED
    assert job.error == "swept"
    assert (await queue.count("active"), await queue.count("queued")) == (0, 1)


async def test_job_whose_worker_died_before_starting_it_is_aborted_without_retries(queue):
    await queue.enqueue("noop", retries=0)
    job = await queue.dequeue()

    assert await queue.sweep(lock=1, abort=0.1) == []
    assert await next_sweep(queue) == [job.id]

    await job.refresh()
    assert job.status == saq.Status.ABORTED
    assert job.error == "swept"


async def test_job_dequeued_again_between_sweeps_is_left_alone(queue):
    """Each sweep finds the job in the gap, but for a different dequeue."""
    await queue.enqueue("noop", retries=5, retry_delay=0)
    job = await queue.dequeue()
    assert await queue.sweep(lock=1, abort=0.1) == []

    await start(job)
    await job.retry("cancelled")
    job = await queue.dequeue()

    assert await next_sweep(queue) == []
    await job.refresh()
    assert job.status == saq.Status.QUEUED
    assert job.error == "cancelled"


async def test_job_past_its_timeout_is_swept_at_once(queue):
    await queue.enqueue("noop", retries=1, timeout=1)
    job = await queue.dequeue()
    await start(job)
    await asyncio.sleep(1.2)

    assert await queue.sweep(lock=1, abort=0.1) == [job.id]

    await job.refresh()
    assert job.status == saq.Status.ABORTED
    assert job.error == "swept"


async def test_active_list_entry_with_no_job_is_removed_at_once(queue):
    await queue.redis.rpush(queue.namespace("active"), "saq:job:gone")

    assert await queue.sweep(lock=1, abort=0.1) == ["saq:job:gone"]

    assert await queue.count("active") == 0


async def test_sweep_does_nothing_while_another_holds_the_lock(queue):
    await queue.enqueue("noop", retries=0)
    job = await queue.dequeue()
    assert await queue.sweep(lock=60, abort=0.1) == []

    # A second and third sweep inside the lock are not sightings of the job.
    assert await queue.sweep(lock=60, abort=0.1) == []
    assert await queue.sweep(lock=60, abort=0.1) == []

    await job.refresh()
    assert job.status == saq.Status.QUEUED
