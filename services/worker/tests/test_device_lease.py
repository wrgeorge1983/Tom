"""How long a job keeps its device, against a real Redis."""

import asyncio
import logging
import uuid

import pytest
from saq.job import Job

from tom_worker.semaphore import DeviceSemaphore, device_lease

pytestmark = pytest.mark.integration


@pytest.fixture
def device() -> str:
    return f"test-{uuid.uuid4().hex[:12]}:22"


@pytest.fixture(autouse=True)
def short_lease(monkeypatch):
    monkeypatch.setattr(DeviceSemaphore, "LEASE_TTL", 2)


@pytest.fixture
def job(queue) -> Job:
    return Job(function="device_job", queue=queue, retries=1, attempts=1)


@pytest.fixture
def lease(redis_client, device, job):
    return device_lease({"job": job}, redis_client, device, job.id, 60)


async def test_a_job_that_outlasts_the_lease_period_keeps_its_device(
    redis_client, device, lease
):
    other = DeviceSemaphore(redis_client, device)

    async with lease:
        for _ in range(10):
            await asyncio.sleep(0.5)
            assert not await other.acquire_lease("other")

    assert await other.acquire_lease("other")
    await other.release_lease("other")


async def test_a_failed_job_frees_its_device(redis_client, device, lease):
    other = DeviceSemaphore(redis_client, device)

    with pytest.raises(ConnectionError):
        async with lease:
            raise ConnectionError("TCP connection to device failed")

    await asyncio.sleep(1)
    assert await other.acquire_lease("other")
    await other.release_lease("other")


async def test_a_lease_nobody_renews_expires(redis_client, device):
    dead = DeviceSemaphore(redis_client, device)
    other = DeviceSemaphore(redis_client, device)
    assert await dead.acquire_lease("dead")
    assert not await other.acquire_lease("other")

    await asyncio.sleep(3)

    assert await other.acquire_lease("other")
    await other.release_lease("other")


async def test_renewing_after_release_does_not_take_the_device(redis_client, device):
    semaphore = DeviceSemaphore(redis_client, device)
    assert await semaphore.acquire_lease("holder")
    assert await semaphore.renew_lease("holder")
    await semaphore.release_lease("holder")

    assert not await semaphore.renew_lease("holder")
    assert await semaphore.acquire_lease("other")
    await semaphore.release_lease("other")


async def test_losing_the_lease_is_logged_and_the_job_carries_on(
    job, lease, caplog
):
    caplog.set_level(logging.ERROR)

    async with lease as semaphore:
        await semaphore.release_lease(job.id)
        await asyncio.sleep(1)

    assert "Lost the lease" in caplog.text
