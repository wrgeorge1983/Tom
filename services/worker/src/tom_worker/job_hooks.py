"""SAQ hooks that run around every job: log lines and statistics."""

import logging
import time

import saq
import saq.types
from saq.job import TERMINAL_STATUSES, Job

from tom_worker.device_line import DeviceLine
from tom_worker.job_info import format_age, job_age, job_info
from tom_worker.monitoring import record_job_stats
from tom_worker.retry_handler import RETRY_STATE_KEY

logger = logging.getLogger(__name__)


async def before_job_process(ctx: saq.types.Context):
    """Record job start time for duration tracking."""
    ctx["job_start_time"] = time.time()


def job_progress(job: Job) -> str:
    """How far a job has got, for log lines."""
    retry_state = job.meta.get(RETRY_STATE_KEY, {})
    return (
        f"execution {retry_state.get('executions', '?')}"
        f"/{retry_state.get('budget', '?')}, dequeue {job.attempts}, "
        f"{format_age(job_age(job))}"
    )


def log_job_start(ctx: saq.types.Context) -> None:
    """Log that a job has its device and is about to use it.

    Called once the device lease is held, because SAQ's own hook also runs for
    every poll of a busy device.
    """
    job = ctx["job"]
    info = job_info(job)
    logger.info(
        f"Worker {ctx.get('worker_id', 'unknown')}: Starting job {job.id} "
        f"[{job.function}] for device {info.label} "
        f"({job_progress(job)}, commands: {len(info.commands)})"
    )


async def after_job_process(ctx: saq.types.Context):
    """Let the next job use the device, and record job stats."""
    job = ctx["job"]
    worker_id = ctx["worker_id"]
    monitoring_redis = ctx["monitoring_redis"]

    info = job_info(job)
    if info.device_id and job.status in TERMINAL_STATUSES:
        await DeviceLine(ctx["redis_client"], info.device_id, job.queue).leave(job)

    device = info.label
    command = ", ".join(info.commands[:3]) or None

    error = str(job.error) if job.error else None
    requeued = job.status == saq.Status.QUEUED

    if requeued and error == "cancelled":
        # A poll that found the device busy, or a cancellation at worker
        # shutdown. Neither is an outcome of running the job.
        logger.debug(
            f"Worker {worker_id}: Requeued job {job.id} "
            f"for device {device} (dequeue {job.attempts})"
        )
        return

    status = "success" if job.status == saq.Status.COMPLETE else "failed"

    duration = None
    if "job_start_time" in ctx:
        duration = time.time() - ctx["job_start_time"]

    progress = job_progress(job)

    if status == "success":
        logger.info(
            f"Worker {worker_id}: Completed job {job.id} "
            f"for device {device} in {duration:.2f}s ({progress})"
        )
    else:
        # The last line of the error usually has the actual exception
        error_summary = "Unknown error"
        if error:
            error_lines = error.strip().split("\n")
            if error_lines:
                error_summary = error_lines[-1][:200]

        if requeued:
            logger.warning(
                f"Worker {worker_id}: Execution failed for job {job.id} "
                f"for device {device} after {duration:.2f}s ({progress}), "
                f"retrying in {job.retry_delay:.1f}s: {error_summary}"
            )
        else:
            logger.error(
                f"Worker {worker_id}: FAILED job {job.id} "
                f"for device {device} after {duration:.2f}s ({progress}): "
                f"{error_summary}"
            )

    # Record stats
    await record_job_stats(
        monitoring_redis,
        worker_id,
        info.host,
        status,
        error=error,
        duration=duration,
        job_id=job.id,
        credential_id=info.credential_id,
        command=command,
        attempts=job.attempts,
    )
