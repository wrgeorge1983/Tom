import asyncio
import logging
from contextlib import asynccontextmanager

import redis.asyncio as redis
import saq.types

from tom_worker.exceptions import PermanentException
from tom_worker.retry_handler import RetryHandler

logger = logging.getLogger(__name__)


class DeviceSemaphore:
    def __init__(
        self, redis_client: redis.Redis, device_id: str, max_concurrent_tasks: int = 1
    ):
        self.redis_client = redis_client
        self.device_id = device_id
        self.max_concurrent_tasks = max_concurrent_tasks
        self.lease_key = f"device_lease:{device_id}"
        self.lease_ttl = 120  # 2 minute lease timeout if not cancelled earlier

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
    - Polling a busy device, within the max_queue_wait budget
    - Retry accounting for the execution (see retry_handler)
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

    semaphore = DeviceSemaphore(redis_client=redis_client, device_id=device_id)
    if not await semaphore.acquire_lease(job_id):
        RetryHandler.handle_device_busy(job, label, max_queue_wait)
        # SAQ re-queues a cancelled job without logging a traceback or
        # treating it as a failure.
        raise asyncio.CancelledError()

    try:
        RetryHandler.begin_execution(job, label)
        yield semaphore
    except PermanentException as e:
        job.retries = job.attempts
        logger.error(f"Job {job_id}: Non-retryable error for {label}: {e}")
        raise
    finally:
        await semaphore.release_lease(job_id)
