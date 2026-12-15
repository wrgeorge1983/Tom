"""A worker's view of the line of jobs waiting for a device."""

import logging
import time

import redis.asyncio as redis
from saq.job import Job, Status

from tom_shared.device_line import join_line, line_key
from tom_worker.queue import TomQueue

logger = logging.getLogger(__name__)


class DeviceLine:
    """Decides whether it is a job's turn to use a device.

    A job stays in line until it is finished, so one that is going to be
    retried keeps later jobs waiting.

    Nothing has to remove a job that dies. Whoever is behind it checks with SAQ
    whether it is still going to run, and drops it if not.
    """

    # An active job takes its lease moments after it starts. One that has been
    # active for this many seconds without a lease has lost its worker.
    LEASE_GRACE = 120

    # Seconds allowed for SAQ to store the outcome of a job that has just given
    # up its lease.
    OUTCOME_GRACE = 10

    def __init__(
        self, redis_client: redis.Redis, device_id: str, queue: TomQueue
    ) -> None:
        self.redis_client = redis_client
        self.queue = queue
        self.device_id = device_id
        self.key = line_key(device_id)
        self.lease_key = f"device_lease:{device_id}"

    @staticmethod
    def _outcome_key(job_id: str) -> str:
        return f"device_line_outcome:{job_id}"

    async def is_next(self, job: Job) -> bool:
        """Whether no earlier job is still going to use the device."""
        await join_line(self.redis_client, self.device_id, job.id, job.queued)

        while first := await self.redis_client.zrange(self.key, 0, 0):
            job_id = first[0].decode()
            if job_id == job.id:
                return True
            if await self._will_use_device(job_id):
                return False
            logger.debug(
                f"Job {job_id} is finished or lost its worker; dropping it from "
                f"the line for {self.device_id}"
            )
            await self.redis_client.zrem(self.key, job_id)
        return True

    async def _will_use_device(self, job_id: str) -> bool:
        job = await self.queue.unfinished_job(job_id)
        if job is None:
            return False
        if job.status != Status.ACTIVE:
            return True
        if time.time() - job.started / 1000 < self.LEASE_GRACE:
            return True

        expires = await self.redis_client.zscore(self.lease_key, job_id)
        if expires is not None and expires > time.time():
            return True
        return bool(await self.redis_client.exists(self._outcome_key(job_id)))

    async def expect_outcome(self, job: Job) -> None:
        """Keep a job's place while SAQ stores how its execution ended.

        Until then a long execution that has given up its lease looks the same
        as one whose worker died.
        """
        await self.redis_client.set(
            self._outcome_key(job.id), 1, ex=self.OUTCOME_GRACE
        )

    async def leave(self, job: Job) -> None:
        """Take a finished job out of line and start the next one.

        The next job would find out by itself on its next poll.
        """
        if not await self.redis_client.zrem(self.key, job.id):
            return
        if first := await self.redis_client.zrange(self.key, 0, 0):
            await self.queue.run_now(first[0].decode())
