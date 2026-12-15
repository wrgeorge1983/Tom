import asyncio
import logging
from contextlib import asynccontextmanager

import redis.asyncio as redis
import saq.types

from tom_worker.device_line import DeviceLine
from tom_worker.exceptions import PermanentException
from tom_worker.job_hooks import log_job_start
from tom_worker.retry_handler import RetryHandler

logger = logging.getLogger(__name__)


class DeviceSemaphore:
    # Seconds a lease lasts without renewal. The holder renews it for as long as
    # it runs, so this only bounds how long a dead worker blocks a device.
    LEASE_TTL = 120

    def __init__(
        self, redis_client: redis.Redis, device_id: str, max_concurrent_tasks: int = 1
    ):
        self.redis_client = redis_client
        self.device_id = device_id
        self.max_concurrent_tasks = max_concurrent_tasks
        self.lease_key = f"device_lease:{device_id}"
        self.lease_ttl = self.LEASE_TTL

    async def acquire_lease(self, job_id: str) -> bool:
        """Try to acquire a lease for this device.  True if successful"""

        lua_script = """
        local lease_key = KEYS[1]
        local job_id = ARGV[1]
        local max_concurrent = tonumber(ARGV[2])
        local lease_ttl = tonumber(ARGV[3])
        local current_time = redis.call('TIME')[1]
        
        -- Clean up expired leases first
        redis.call('ZREMRANGEBYSCORE', lease_key, 0, current_time)
        
        -- Check current lease count 
        local current_count = redis.call('ZCARD', lease_key)
        if current_count >= max_concurrent then
            return 0 -- Reject: no more leases available
        end 
        
        -- Acquire a lease
        local expire_time = current_time + lease_ttl
        redis.call('ZADD', lease_key, expire_time, job_id)
        redis.call('EXPIRE', lease_key, lease_ttl * 2) -- Expire lease if not used within 2x lease_ttl
        return 1 
        
        """
        result = await self.redis_client.eval(
            lua_script,
            1,
            self.lease_key,
            job_id,
            str(self.max_concurrent_tasks),
            str(self.lease_ttl),
        )
        return bool(result)

    async def renew_lease(self, job_id: str) -> bool:
        """Extend a lease that this job still holds. False if it no longer does.

        Never creates a lease, so a renewal that reaches Redis after the
        release cannot bring the lease back.
        """

        lua_script = """
        local lease_key = KEYS[1]
        local job_id = ARGV[1]
        local lease_ttl = tonumber(ARGV[2])

        if not redis.call('ZSCORE', lease_key, job_id) then
            return 0
        end

        local current_time = redis.call('TIME')[1]
        redis.call('ZADD', lease_key, current_time + lease_ttl, job_id)
        redis.call('EXPIRE', lease_key, lease_ttl * 2)
        return 1
        """
        result = await self.redis_client.eval(
            lua_script, 1, self.lease_key, job_id, str(self.lease_ttl)
        )
        return bool(result)

    async def keep_lease(self, job_id: str, label: str) -> None:
        """Renew a held lease until cancelled.

        Losing the lease does not stop the job: interrupting a device session
        partway, such as during a configuration push, is worse than sharing the
        device.
        """
        while True:
            await asyncio.sleep(self.lease_ttl / 4)
            try:
                renewed = await self.renew_lease(job_id)
            except redis.RedisError as e:
                logger.warning(
                    f"Job {job_id}: Could not renew the lease for {label}: {e}"
                )
                continue
            if not renewed:
                logger.error(
                    f"Job {job_id}: Lost the lease for {label} while running. "
                    f"Another job may use the device at the same time."
                )
                return

    async def release_lease(self, job_id: str):
        """Release a lease for this device"""
        await self.redis_client.zrem(self.lease_key, job_id)


@asynccontextmanager
async def device_lease(
    ctx: saq.types.Context,
    redis_client: redis.Redis,
    device_id: str,
    job_id: str,
    max_queue_wait: int,
    device_label: str | None = None,
):
    """
    Async context manager that holds the device lease for one execution.

    Handles:
    - Failing a job that has outlived its maximum lifetime
    - Waiting for the jobs accepted before this one (see DeviceLine)
    - Polling until it is this job's turn, within the max_queue_wait budget
    - Retry accounting for the execution (see retry_handler)
    - Renewing the lease for as long as the execution runs
    - Marking non-retryable errors (auth failures, permanent errors)
    - Lease release on exit

    Usage:
        async with device_lease(ctx, redis_client, device_id, job_id, max_queue_wait):
            async with await SomeAdapter.from_model(model, creds) as adapter:
                result = await adapter.send_commands(commands)
    """
    job = ctx["job"]
    # device_id keys the lease. The label is what log lines and errors show.
    label = device_label or device_id
    RetryHandler.check_lifetime(job, max_queue_wait)

    line = DeviceLine(redis_client, device_id, job.queue)
    semaphore = DeviceSemaphore(redis_client=redis_client, device_id=device_id)
    if not await line.is_next(job) or not await semaphore.acquire_lease(job_id):
        RetryHandler.handle_device_busy(job, label, max_queue_wait)
        # SAQ re-queues a cancelled job without logging a traceback or
        # treating it as a failure.
        raise asyncio.CancelledError()

    renewal = asyncio.create_task(semaphore.keep_lease(job_id, label))
    try:
        RetryHandler.begin_execution(job, label)
        log_job_start(ctx)
        yield semaphore
    except PermanentException as e:
        job.retries = job.attempts
        logger.error(f"Job {job_id}: Non-retryable error for {label}: {e}")
        raise
    finally:
        renewal.cancel()
        await line.expect_outcome(job)
        await semaphore.release_lease(job_id)
