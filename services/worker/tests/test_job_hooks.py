"""The log lines and statistics written around each job, through a real SAQ
worker and Redis."""

import asyncio
import logging
import re
import time

import pytest
import saq

from tom_shared.models import NetmikoSendCommandModel, StoredCredential
from tom_worker.job_hooks import after_job_process, before_job_process
from tom_worker.retry_handler import RetryHandler
from tom_worker.semaphore import DeviceSemaphore, device_lease

pytestmark = pytest.mark.integration

TERMINAL = {saq.Status.COMPLETE, saq.Status.FAILED, saq.Status.ABORTED}
LABEL = "router1 (192.0.2.10:22)"


async def reachable(ctx, json: str):
    async with device_lease(ctx, ctx["redis_client"], "192.0.2.10:22", ctx["job"].id, 60, LABEL):
        return "ok"


async def unreachable(ctx, json: str):
    async with device_lease(ctx, ctx["redis_client"], "192.0.2.10:22", ctx["job"].id, 60, LABEL):
        raise ConnectionError("TCP connection to device failed")


async def run_job(queue, redis_client, function: str, retries: int) -> saq.Job:
    def startup(ctx):
        ctx["redis_client"] = redis_client
        ctx["monitoring_redis"] = redis_client
        ctx["worker_id"] = "worker-test"

    model = NetmikoSendCommandModel(
        host="192.0.2.10",
        port=22,
        device_name="router1",
        device_type="cisco_ios",
        commands=["show version"],
        credential=StoredCredential(credential_id="lab"),
    )

    worker = saq.Worker(
        queue,
        functions=[("reachable", reachable), ("unreachable", unreachable)],
        startup=startup,
        before_process=before_job_process,
        after_process=after_job_process,
    )
    worker_task = asyncio.create_task(worker.start())
    job = await queue.enqueue(
        function, timeout=10, retries=retries, retry_delay=0.1, json=model.model_dump_json()
    )

    try:
        end = time.monotonic() + 30
        while time.monotonic() < end:
            await job.refresh()
            if job.status in TERMINAL:
                break
            await asyncio.sleep(0.1)
    finally:
        await worker.stop()
        await worker_task

    return job


def hook_lines(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "tom_worker.job_hooks"
    ]


async def test_completed_job_lines_name_the_device_and_the_job_age(
    queue, redis_client, caplog
):
    caplog.set_level(logging.INFO)

    job = await run_job(queue, redis_client, "reachable", retries=3)

    assert job.status == saq.Status.COMPLETE
    start, outcome = hook_lines(caplog)
    assert re.fullmatch(
        re.escape(
            f"Worker worker-test: Starting job {job.id} [reachable] "
            f"for device {LABEL} (execution 1/3, dequeue 1, age "
        )
        + r"\d+s, commands: 1\)",
        start,
    )
    assert outcome.startswith(
        f"Worker worker-test: Completed job {job.id} for device {LABEL} in "
    )
    assert re.search(r"\(execution 1/3, dequeue 1, age \d+s\)$", outcome)


async def test_failed_job_lines_show_each_execution_and_the_final_failure(
    queue, redis_client, caplog
):
    caplog.set_level(logging.INFO)

    job = await run_job(queue, redis_client, "unreachable", retries=2)

    assert job.status == saq.Status.FAILED
    lines = hook_lines(caplog)
    retried = [line for line in lines if "Execution failed" in line]
    failed = [line for line in lines if "FAILED job" in line]
    assert len(retried) == 1
    assert f"for device {LABEL}" in retried[0]
    assert "(execution 1/2, dequeue 1, age " in retried[0]
    assert retried[0].endswith("ConnectionError: TCP connection to device failed")
    assert len(failed) == 1
    assert "(execution 2/2, dequeue 2, age " in failed[0]


async def test_a_job_waiting_for_its_device_logs_one_start(
    queue, redis_client, caplog, monkeypatch
):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(RetryHandler, "GATING_RETRY_INTERVAL", 0.1)
    semaphore = DeviceSemaphore(redis_client, "192.0.2.10:22")
    assert await semaphore.acquire_lease("another-job")

    async def free_the_device():
        await asyncio.sleep(3)
        await semaphore.release_lease("another-job")

    release = asyncio.create_task(free_the_device())
    job = await run_job(queue, redis_client, "reachable", retries=3)
    await release

    assert job.status == saq.Status.COMPLETE
    assert job.attempts > 2
    starts = [line for line in hook_lines(caplog) if "Starting job" in line]
    assert len(starts) == 1
    assert f"(execution 1/3, dequeue {job.attempts}, age " in starts[0]


async def test_statistics_are_recorded_under_the_device_address(queue, redis_client):
    await redis_client.delete("tom:stats:device:192.0.2.10")

    await run_job(queue, redis_client, "reachable", retries=3)

    assert await redis_client.exists("tom:stats:device:192.0.2.10")
