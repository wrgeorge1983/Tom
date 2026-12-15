"""Job lifecycle through a real SAQ worker and Redis."""

import asyncio
import time
from collections import Counter

import pytest
import saq

from tom_worker.retry_handler import RETRY_STATE_KEY, RetryHandler
from tom_worker.semaphore import device_lease

pytestmark = pytest.mark.integration

DEVICE = "192.0.2.1:22"
TERMINAL = {saq.Status.COMPLETE, saq.Status.FAILED, saq.Status.ABORTED}


class Device:
    """Stands in for the code that talks to a device while holding its lease."""

    def __init__(self, reachable: bool):
        self.reachable = reachable
        self.executions: Counter[str] = Counter()
        self.in_use = 0
        self.max_in_use = 0

    async def job(self, ctx):
        job = ctx["job"]
        async with device_lease(ctx, ctx["redis_client"], DEVICE, job.id, 60):
            self.executions[job.key] += 1
            self.in_use += 1
            self.max_in_use = max(self.max_in_use, self.in_use)
            try:
                await asyncio.sleep(0.2)
                if not self.reachable:
                    raise ConnectionError("TCP connection to device failed")
                return "ok"
            finally:
                self.in_use -= 1


async def run_jobs(queue, redis_client, device: Device, count: int, deadline: float):
    """Enqueue jobs the way the controller does and run them to the deadline."""

    def startup(ctx):
        ctx["redis_client"] = redis_client

    # SAQ's sweep aborts any job it finds in the active list whose stored status
    # is not yet ACTIVE, which is true of every job for a moment after dequeue.
    # A worker sweeps as it starts. Sweeping here first takes the 60s sweep lock,
    # so the worker's own sweeps do nothing for the length of the test.
    await queue.sweep()

    worker = saq.Worker(queue, functions=[("device_job", device.job)], startup=startup)
    worker_task = asyncio.create_task(worker.start())

    jobs = [
        await queue.enqueue(
            "device_job", timeout=10, retries=3, retry_delay=1.0, retry_backoff=True
        )
        for _ in range(count)
    ]

    try:
        end = time.monotonic() + deadline
        while time.monotonic() < end:
            for job in jobs:
                await job.refresh()
            if all(job.status in TERMINAL for job in jobs):
                break
            await asyncio.sleep(0.25)
    finally:
        await worker.stop()
        await worker_task

    return jobs


@pytest.fixture(autouse=True)
def fast_polling(monkeypatch):
    monkeypatch.setattr(RetryHandler, "GATING_RETRY_INTERVAL", 0.1)


async def test_jobs_for_an_unreachable_device_stop_at_their_budget(queue, redis_client):
    device = Device(reachable=False)

    jobs = await run_jobs(queue, redis_client, device, count=3, deadline=60)

    assert [job.status for job in jobs] == [saq.Status.FAILED] * 3
    for job in jobs:
        assert device.executions[job.key] == 3
        assert job.meta[RETRY_STATE_KEY]["executions"] == 3
        assert "ConnectionError" in job.error


async def test_jobs_for_one_device_run_one_at_a_time(queue, redis_client):
    device = Device(reachable=True)

    jobs = await run_jobs(queue, redis_client, device, count=4, deadline=60)

    assert [job.status for job in jobs] == [saq.Status.COMPLETE] * 4
    assert device.max_in_use == 1
    for job in jobs:
        assert device.executions[job.key] == 1
