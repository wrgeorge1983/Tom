import time

import pytest
import saq
from saq.job import Job

from tom_worker.exceptions import GatingException, PermanentException
from tom_worker.retry_handler import RETRY_STATE_KEY, RetryHandler

DEVICE = "192.0.2.1:22"

# Jobs need a queue to report their id. Nothing here connects to it.
QUEUE = saq.Queue.from_url("redis://localhost")


def new_job(retries: int = 3) -> Job:
    """A job as the controller enqueues it, before its first dequeue."""
    return Job(
        function="send_commands_netmiko",
        retries=retries,
        retry_delay=1.0,
        retry_backoff=True,
        timeout=60,
        queued=int(time.time() * 1000),
        queue=QUEUE,
    )


def dequeue(job: Job) -> None:
    """What SAQ does to a job each time a worker picks it up."""
    job.attempts += 1


def poll_busy(job: Job, polls: int, max_queue_wait: int = 300) -> None:
    for _ in range(polls):
        dequeue(job)
        RetryHandler.handle_device_busy(job, DEVICE, max_queue_wait)
        assert job.retryable


def execute(job: Job) -> None:
    dequeue(job)
    RetryHandler.begin_execution(job, DEVICE)


def test_budget_allows_exactly_the_requested_executions():
    job = new_job(retries=3)

    execute(job)
    assert job.retryable
    execute(job)
    assert job.retryable
    execute(job)
    assert not job.retryable


def test_polling_a_busy_device_does_not_consume_the_budget():
    job = new_job(retries=3)

    poll_busy(job, 40)
    execute(job)

    assert job.meta[RETRY_STATE_KEY]["executions"] == 1
    assert job.retries - job.attempts == 2


def test_budget_does_not_grow_when_every_execution_waits_for_the_device():
    job = new_job(retries=3)

    executions = 0
    while True:
        poll_busy(job, 15)
        execute(job)
        executions += 1
        if not job.retryable:
            break
        assert executions < 10, "job is still retryable long after its budget"

    assert executions == 3


def test_retry_delay_ignores_dequeues_spent_polling():
    job = new_job(retries=3)

    poll_busy(job, 40)
    execute(job)

    # SAQ would otherwise back off by 2**40 seconds here.
    assert job.retry_backoff is False
    assert job.retry_delay <= 1.0


def test_retry_delay_is_capped():
    job = new_job(retries=50)

    for _ in range(40):
        execute(job)
        assert job.retry_delay <= RetryHandler.MAX_RETRY_DELAY


def test_polling_uses_a_fixed_interval():
    job = new_job()

    poll_busy(job, 3)

    assert job.retry_delay == RetryHandler.GATING_RETRY_INTERVAL
    assert job.retry_backoff is False


def test_device_busy_past_max_queue_wait_fails_permanently():
    job = new_job()
    poll_busy(job, 2, max_queue_wait=300)
    job.meta[RETRY_STATE_KEY]["gating_start"] = time.time() - 301

    dequeue(job)
    with pytest.raises(GatingException):
        RetryHandler.handle_device_busy(job, DEVICE, 300)

    assert not job.retryable


def test_each_execution_gets_its_own_queue_wait():
    job = new_job()
    poll_busy(job, 2)
    execute(job)

    assert job.meta[RETRY_STATE_KEY]["gating_start"] is None


def test_job_from_an_older_worker_gets_one_execution():
    job = new_job()
    job.attempts = 22
    job.retries = 999999

    execute(job)

    assert job.meta[RETRY_STATE_KEY]["budget"] == 1
    assert not job.retryable


def test_job_past_its_maximum_lifetime_fails_permanently():
    job = new_job(retries=3)
    dequeue(job)
    limit = RetryHandler.max_lifetime(job, 300)
    job.queued = int((time.time() - limit - 1) * 1000)

    with pytest.raises(PermanentException):
        RetryHandler.check_lifetime(job, 300)

    assert not job.retryable


def test_job_within_its_maximum_lifetime_continues():
    job = new_job(retries=3)
    dequeue(job)
    limit = RetryHandler.max_lifetime(job, 300)
    job.queued = int((time.time() - limit + 60) * 1000)

    RetryHandler.check_lifetime(job, 300)


def test_job_without_a_timeout_has_no_maximum_lifetime():
    job = new_job()
    job.timeout = 0
    dequeue(job)
    job.queued = int((time.time() - 30 * 86400) * 1000)

    RetryHandler.check_lifetime(job, 300)
