"""The order in which jobs for one device run, against a real Redis."""

import asyncio
import time
import uuid

import pytest
import saq
from saq.utils import now

from tom_shared.device_line import join_line, line_key
from tom_worker.device_line import DeviceLine
from tom_worker.job_hooks import after_job_process, before_job_process
from tom_worker.retry_handler import RetryHandler
from tom_worker.semaphore import DeviceSemaphore, device_lease

pytestmark = pytest.mark.integration

TERMINAL = {saq.Status.COMPLETE, saq.Status.FAILED, saq.Status.ABORTED}


@pytest.fixture
def host() -> str:
    return f"test-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def line(redis_client, host, queue) -> DeviceLine:
    return DeviceLine(redis_client, f"{host}:22", queue)


@pytest.fixture
def accept(queue, redis_client, host):
    """Accepts a job the way the controller does."""

    async def accept(function: str = "push", **options) -> saq.Job:
        job = await queue.enqueue(
            function,
            json=f'{{"host": "{host}", "port": 22}}',
            **{"timeout": 10, "retries": 3, "retry_delay": 0.5, **options},
        )
        await join_line(redis_client, f"{host}:22", job.id, job.queued)
        await asyncio.sleep(0.002)  # Accepted times are in milliseconds.
        return job

    return accept


async def start(job: saq.Job, started: int | None = None) -> None:
    """What a worker does with a job it has just dequeued."""
    job.started = started or now()
    job.attempts += 1
    await job.update(status=saq.Status.ACTIVE)


class Device:
    """Records which job used the device, in order."""

    def __init__(self, host: str) -> None:
        self.device_id = f"{host}:22"
        self.used_by: list[str] = []
        self.fail_first: set[str] = set()

    async def push(self, ctx, json: str):
        job = ctx["job"]
        async with device_lease(ctx, ctx["redis_client"], self.device_id, job.id, 60):
            self.used_by.append(job.id)
            await asyncio.sleep(0.1)
            if job.id in self.fail_first:
                self.fail_first.remove(job.id)
                raise ConnectionError("TCP connection to device failed")

    async def cached(self, ctx, json: str):
        """A job answered from cache, which never asks for the device."""
        await asyncio.sleep(0.5)


async def run(queue, redis_client, device: Device, jobs: list[saq.Job], limit: float):
    """Run jobs to completion. Returns how long that took."""

    def startup(ctx):
        ctx["redis_client"] = redis_client
        ctx["monitoring_redis"] = redis_client
        ctx["worker_id"] = "worker-test"

    worker = saq.Worker(
        queue,
        functions=[("push", device.push), ("cached", device.cached)],
        startup=startup,
        before_process=before_job_process,
        after_process=after_job_process,
    )
    began = time.monotonic()
    worker_task = asyncio.create_task(worker.start())
    try:
        async with asyncio.timeout(limit):
            while True:
                for job in jobs:
                    await job.refresh()
                if all(job.status in TERMINAL for job in jobs):
                    took = time.monotonic() - began
                    # The hook after the last job runs once its outcome is stored.
                    await asyncio.sleep(0.2)
                    return took
                await asyncio.sleep(0.05)
    finally:
        await worker.stop()
        await worker_task


async def test_a_later_job_does_not_take_an_idle_device(line, accept):
    first, second = await accept(), await accept()

    assert not await line.is_next(second)
    assert await line.is_next(first)


async def test_order_is_by_acceptance_even_if_the_first_job_joins_last(
    queue, redis_client, line, accept
):
    first, second = await accept(), await accept()
    await redis_client.delete(line.key)

    assert await line.is_next(second)
    assert await line.is_next(first)
    assert not await line.is_next(second)


async def test_jobs_run_in_the_order_they_were_accepted(
    queue, redis_client, host, accept
):
    device = Device(host)
    jobs = [await accept() for _ in range(8)]

    await run(queue, redis_client, device, jobs, limit=30)

    assert device.used_by == [job.id for job in jobs]


async def test_a_job_that_will_be_retried_keeps_its_place(
    queue, redis_client, host, accept
):
    device = Device(host)
    first, second = await accept(), await accept()
    device.fail_first.add(first.id)

    await run(queue, redis_client, device, [first, second], limit=30)

    assert device.used_by == [first.id, first.id, second.id]


async def test_the_next_job_starts_without_waiting_for_its_poll(
    queue, redis_client, host, accept, monkeypatch
):
    monkeypatch.setattr(RetryHandler, "GATING_RETRY_INTERVAL", 60.0)
    device = Device(host)
    jobs = [await accept() for _ in range(4)]

    took = await run(queue, redis_client, device, jobs, limit=20)

    assert device.used_by == [job.id for job in jobs]
    assert took < 5


async def test_a_job_answered_from_cache_lets_the_next_one_start(
    queue, redis_client, host, accept, monkeypatch
):
    monkeypatch.setattr(RetryHandler, "GATING_RETRY_INTERVAL", 60.0)
    device = Device(host)
    jobs = [await accept("cached"), await accept()]

    await run(queue, redis_client, device, jobs, limit=20)

    assert device.used_by == [jobs[1].id]


async def test_finished_jobs_leave_nothing_in_line(queue, redis_client, host, accept):
    jobs = [await accept() for _ in range(3)]

    await run(queue, redis_client, Device(host), jobs, limit=20)

    assert not await redis_client.exists(line_key(f"{host}:22"))


async def test_an_aborted_job_does_not_hold_up_the_line(queue, line, accept):
    first, second = await accept(), await accept()

    await queue.abort(first, "cancelled by the user")

    assert await line.is_next(second)


async def test_a_job_missing_from_the_queue_does_not_hold_up_the_line(
    redis_client, line, accept
):
    first, second = await accept(), await accept()

    await redis_client.delete(first.id)

    assert await line.is_next(second)


async def test_a_job_that_lost_its_worker_holds_the_line_no_longer_than_a_lease(
    line, accept
):
    first, second = await accept(timeout=3600), await accept()

    await start(first)
    assert not await line.is_next(second)

    await start(first, started=now() - (DeviceLine.LEASE_GRACE + 1) * 1000)
    assert await line.is_next(second)


async def test_a_long_execution_keeps_its_place_until_its_outcome_is_stored(
    redis_client, line, accept, monkeypatch
):
    monkeypatch.setattr(DeviceLine, "OUTCOME_GRACE", 1)
    first, second = await accept(timeout=3600), await accept()
    await start(first, started=now() - (DeviceLine.LEASE_GRACE + 1) * 1000)
    semaphore = DeviceSemaphore(redis_client, line.device_id)
    assert await semaphore.acquire_lease(first.id)
    assert not await line.is_next(second)

    await line.expect_outcome(first)
    await semaphore.release_lease(first.id)
    assert not await line.is_next(second)

    await asyncio.sleep(1.2)
    assert await line.is_next(second)


async def test_run_now_leaves_a_job_that_is_not_waiting_alone(queue, accept):
    job = await accept()

    await queue.run_now(job.id)
    assert await queue.count("queued") == 1

    dequeued = await queue.dequeue()
    await start(dequeued)
    await queue.run_now(job.id)
    assert await queue.count("queued") == 0

    await dequeued.finish(saq.Status.COMPLETE)
    await queue.run_now(job.id)
    assert await queue.count("queued") == 0
