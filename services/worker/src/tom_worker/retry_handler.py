"""Retry accounting for device jobs.

SAQ counts every dequeue as an attempt. Tom re-queues a job each time it finds
its device busy, so SAQ's counter mixes two different things: polls of a busy
device, and executions against the device. Only executions may consume the
caller's retry budget or drive backoff.

This module keeps that accounting in ``job.meta``, which SAQ persists with the
job across retries, and derives SAQ's own retry fields from it before each
outcome. The caller's budget is captured once and never rewritten.
"""

import logging
import time
from typing import Any

from saq.job import Job
from saq.utils import exponential_backoff

from tom_worker.exceptions import GatingException, PermanentException

logger = logging.getLogger(__name__)

RETRY_STATE_KEY = "retry_state"


class RetryHandler:
    # Seconds between polls of a busy device.
    GATING_RETRY_INTERVAL = 2.0

    # Upper bound on the delay between executions.
    MAX_RETRY_DELAY = 30.0

    @staticmethod
    def state(job: Job) -> dict[str, Any]:
        """Return the job's retry accounting, creating it on first sight."""
        state = job.meta.get(RETRY_STATE_KEY)
        if state is not None:
            return state

        if job.attempts > 1:
            # The job was first processed by a worker that did not keep this
            # accounting, so job.retries may no longer be the caller's value.
            # Allow one execution and no retries.
            budget = 1
        else:
            budget = max(job.retries, 1)

        state = {
            "budget": budget,
            "base_delay": job.retry_delay,
            "executions": 0,
            "gating_start": None,
            "gating_polls": 0,
        }
        job.meta[RETRY_STATE_KEY] = state
        return state

    @staticmethod
    def max_lifetime(job: Job, max_queue_wait: int) -> float | None:
        """Longest a job can exist if every limit is honored, in seconds.

        Each execution may be preceded by a full wait for the device and
        followed by a full retry delay. Returns None when the job has no
        per-attempt timeout, because its executions are then unbounded by the
        caller's choice.
        """
        if not job.timeout:
            return None
        budget = RetryHandler.state(job)["budget"]
        return budget * (max_queue_wait + job.timeout + RetryHandler.MAX_RETRY_DELAY)

    @staticmethod
    def check_lifetime(job: Job, max_queue_wait: int) -> None:
        """Fail the job permanently if it has outlived its maximum lifetime.

        The retry accounting should make this unreachable. It exists so that an
        accounting error cannot keep a job alive indefinitely.
        """
        limit = RetryHandler.max_lifetime(job, max_queue_wait)
        if limit is None or not job.queued:
            return

        age = time.time() - job.queued / 1000
        if age <= limit:
            return

        job.retries = job.attempts
        raise PermanentException(
            f"Job exceeded its maximum lifetime: {age:.0f}s old, limit {limit:.0f}s "
            f"({job.attempts} dequeues)"
        )

    @staticmethod
    def handle_device_busy(job: Job, device: str, max_queue_wait: int) -> None:
        """Account for a poll that found the device busy.

        Returns after configuring the job to be polled again. Raises
        GatingException, which is permanent, once the job has waited
        max_queue_wait seconds for this execution.
        """
        state = RetryHandler.state(job)
        now = time.time()

        if state["gating_start"] is None:
            state["gating_start"] = now
            state["gating_polls"] = 0
            logger.info(
                f"Job {job.id}: Device {device} is busy or has earlier jobs "
                f"waiting, polling every "
                f"{RetryHandler.GATING_RETRY_INTERVAL}s for up to {max_queue_wait}s"
            )

        state["gating_polls"] += 1
        polls = state["gating_polls"]
        elapsed = now - state["gating_start"]

        if elapsed >= max_queue_wait:
            job.retries = job.attempts
            raise GatingException(
                f"Device {device} stayed busy for {elapsed:.1f}s over {polls} polls "
                f"(max_queue_wait={max_queue_wait}s)"
            )

        job.retries = job.attempts + 1
        job.retry_delay = RetryHandler.GATING_RETRY_INTERVAL
        job.retry_backoff = False

        if polls % 10 == 0:
            logger.info(
                f"Job {job.id}: Device {device} still busy after {polls} polls "
                f"({elapsed:.1f}s elapsed, {max_queue_wait - elapsed:.1f}s remaining)"
            )

    @staticmethod
    def begin_execution(job: Job, device: str) -> None:
        """Account for an execution, once the device lease is held.

        Sets SAQ's retry fields so that a failure of this execution is retried
        only while the caller's budget allows, after a delay based on the
        number of executions rather than the number of dequeues.
        """
        state = RetryHandler.state(job)

        if state["gating_start"] is not None:
            waited = time.time() - state["gating_start"]
            logger.info(
                f"Job {job.id}: Device {device} lease acquired after "
                f"{state['gating_polls']} polls ({waited:.1f}s)"
            )
            state["gating_start"] = None
            state["gating_polls"] = 0

        state["executions"] += 1
        remaining = state["budget"] - state["executions"]

        job.retries = job.attempts + remaining
        job.retry_backoff = False
        job.retry_delay = exponential_backoff(
            attempts=state["executions"],
            base_delay=state["base_delay"],
            max_delay=RetryHandler.MAX_RETRY_DELAY,
            jitter=True,
        )
