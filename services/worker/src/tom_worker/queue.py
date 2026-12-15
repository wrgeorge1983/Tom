"""The Redis queue Tom's workers run on."""

import hashlib
import logging

from saq.job import Job, Status
from saq.queue.redis import RedisQueue

logger = logging.getLogger(__name__)


class TomQueue(RedisQueue):
    """A SAQ Redis queue for jobs that wait their turn for a device.

    Adds what workers need to run those jobs in order (see DeviceLine), and a
    sweep that does not take jobs that are being started.

    SAQ's sweep recovers jobs left on the active list by a worker that died.
    It takes any job there whose stored status is not yet active, and a worker
    starts a job in two steps: it moves the job to the active list, then
    stores the job as active. A sweep that reads the job between the two
    aborts a healthy job. Tom re-queues a job each time it finds its device
    busy, so its jobs pass through that gap often.

    Here a job that is on the active list but not yet active is taken only
    when two consecutive sweeps find its stored record unchanged. A job being
    started is stored as active within milliseconds, so its record has changed
    by the next sweep. A job whose worker died in the gap is recovered one
    sweep later than SAQ would recover it.

    Jobs past their timeout or heartbeat, and active-list entries with no job
    behind them, are handled on the first sweep, as in SAQ. This follows
    RedisQueue.sweep in SAQ 0.25 and 0.26.
    """

    # How long the record of the previous sweep is kept. The comparison does
    # not rely on it expiring; this only stops it outliving an idle queue.
    SEEN_TTL = 3600

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._sweep_seen = self.namespace("sweep_seen")
        self._snapshot_script = None
        self._run_now_script = None

    async def unfinished_job(self, job_id: str) -> Job | None:
        """A job that SAQ is going to run or is running, or None."""
        if await self.redis.zscore(self._incomplete, job_id) is None:
            return None
        return await self._get_job_by_id(job_id)

    async def run_now(self, job_id: str) -> None:
        """Queue a job that is waiting out a retry delay.

        Does to one job what SAQ's schedule does to those that are due. A job
        that is queued, running or finished is left as it is.
        """
        if self._run_now_script is None:
            self._run_now_script = self.redis.register_script(
                """
                local scheduled = redis.call('ZSCORE', KEYS[1], ARGV[1])
                if scheduled and tonumber(scheduled) > 0 then
                    redis.call('ZADD', KEYS[1], 0, ARGV[1])
                    redis.call('RPUSH', KEYS[2], ARGV[1])
                end
                """
            )
        await self._run_now_script(
            keys=[self._incomplete, self._queued], args=[job_id], client=self.redis
        )

    async def _sweep_snapshot(self, lock: int) -> list[tuple[bytes, bytes | None]]:
        """Take the sweep lock and read every job on the active list.

        Returns nothing when another sweep holds the lock.
        """
        if self._snapshot_script is None:
            self._snapshot_script = self.redis.register_script(
                """
                local id_jobs = {}
                if redis.call('EXISTS', KEYS[1]) == 0 then
                    redis.call('SETEX', KEYS[1], ARGV[1], 1)
                    for i, v in ipairs(redis.call('LRANGE', KEYS[2], 0, -1)) do
                        id_jobs[i] = {v, redis.call('GET', v)}
                    end
                end
                return id_jobs
                """
            )
        return await self._snapshot_script(
            keys=[self._sweep, self._active], args=[lock], client=self.redis
        )

    async def sweep(self, lock: int = 60, abort: float = 5.0) -> list[str]:
        id_jobs = await self._sweep_snapshot(lock)
        if not id_jobs:
            return []

        previously_seen = await self.redis.hgetall(self._sweep_seen)
        seen: dict[bytes, bytes] = {}
        missing: list[bytes] = []
        abandoned: list[tuple[bytes, Job, str]] = []

        for job_id, job_bytes in id_jobs:
            job = self.deserialize(job_bytes)
            if job is None:
                missing.append(job_id)
            elif job.stuck:
                abandoned.append((job_id, job, "past its timeout or heartbeat"))
            elif job.status != Status.ACTIVE:
                record = hashlib.sha256(job_bytes).hexdigest().encode()
                if previously_seen.get(job_id) == record:
                    abandoned.append((job_id, job, "dequeued and never started"))
                else:
                    seen[job_id] = record
                    logger.debug(
                        "Job %s is on the active list and not yet active; "
                        "leaving it for the next sweep",
                        job_id.decode(),
                    )

        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.delete(self._sweep_seen)
            if seen:
                pipe.hset(self._sweep_seen, mapping=seen)
                pipe.expire(self._sweep_seen, self.SEEN_TTL)
            await pipe.execute()

        for job_id in missing:
            async with self.redis.pipeline(transaction=True) as pipe:
                await (
                    pipe.lrem(self._active, 0, job_id)
                    .zrem(self._incomplete, job_id)
                    .execute()
                )
            logger.warning("Sweeping missing job %s", job_id.decode())

        for job_id, job, reason in abandoned:
            logger.warning("Sweeping job %s: %s", job_id.decode(), reason)

            await self.abort(job, error=self.swept_error_message)

            try:
                await job.refresh(abort)
            except TimeoutError:
                logger.info("Could not abort job %s", job_id.decode())

            if job.retryable:
                await self.retry(job, error=self.swept_error_message)
            else:
                await self.finish(job, Status.ABORTED, error=self.swept_error_message)

        return [job_id.decode() for job_id in missing] + [
            job_id.decode() for job_id, _, _ in abandoned
        ]
