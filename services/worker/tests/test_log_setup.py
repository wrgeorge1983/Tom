"""What the worker logs about a job, through a real SAQ worker and Redis."""

import asyncio
import logging

import pytest
import saq
from netmiko.exceptions import NetmikoTimeoutException

from tom_shared.models import InlineSSHCredential, NetmikoSendCommandModel
from tom_worker.adapters import NetmikoAdapter
from tom_worker.job_hooks import after_job_process, before_job_process, failure_reason
from tom_worker.log_setup import configure_logging

PASSWORD = "request-password"


async def refused(ctx, json: str):
    model = NetmikoSendCommandModel.model_validate_json(json)
    async with await NetmikoAdapter.from_model(model, credential_store=None):
        pass


async def broken(ctx, json: str):
    raise KeyError("a mistake in Tom")


@pytest.fixture
def restore_logging():
    """Undoes configure_logging, which changes loggers for the whole process."""
    names = ["", "saq", "asyncssh", "httpx", "paramiko", "scrapli"]
    loggers = [logging.getLogger(name) for name in names]
    before = [(lg, lg.level, lg.handlers[:], lg.filters[:]) for lg in loggers]
    yield
    for lg, level, handlers, filters in before:
        lg.setLevel(level)
        lg.handlers[:] = handlers
        lg.filters[:] = filters


@pytest.fixture
def logged(queue, redis_client, restore_logging, capsys):
    """Runs one job to failure and returns what the worker wrote."""

    async def logged(level: int, function) -> list[str]:
        configure_logging(level)

        def startup(ctx):
            ctx["redis_client"] = redis_client
            ctx["monitoring_redis"] = redis_client
            ctx["worker_id"] = "worker-test"

        worker = saq.Worker(
            queue,
            functions=[(function.__name__, function)],
            startup=startup,
            before_process=before_job_process,
            after_process=after_job_process,
        )
        model = NetmikoSendCommandModel(
            host="127.0.0.1",
            port=1,
            device_type="cisco_ios",
            commands=["show version"],
            credential=InlineSSHCredential(username="admin", password=PASSWORD),
        )
        worker_task = asyncio.create_task(worker.start())
        job = await queue.enqueue(
            function.__name__, json=model.model_dump_json(), timeout=10, retries=1
        )
        async with asyncio.timeout(10):
            while job.status != saq.Status.FAILED:
                await asyncio.sleep(0.05)
                await job.refresh()
        await asyncio.sleep(0.2)
        await worker.stop()
        await worker_task
        return capsys.readouterr().out.strip().splitlines()

    return logged


@pytest.mark.integration
async def test_a_failed_connection_is_one_line_with_the_cause(logged):
    (line,) = await logged(logging.INFO, refused)

    assert "ERROR" in line and "FAILED job" in line
    assert line.endswith("NetmikoTimeoutException: TCP connection to device failed.")


@pytest.mark.integration
async def test_a_mistake_in_tom_keeps_its_traceback(logged):
    lines = await logged(logging.INFO, broken)

    assert any("Traceback" in line for line in lines)
    assert PASSWORD not in "\n".join(lines)


@pytest.mark.integration
async def test_debug_has_the_traceback_and_no_password(logged):
    lines = await logged(logging.DEBUG, refused)

    assert any("Traceback" in line for line in lines)
    assert PASSWORD not in "\n".join(lines)


@pytest.mark.parametrize(
    ("exception", "reason"),
    [
        (
            NetmikoTimeoutException(
                "\nA paramiko SSHException occurred during connection creation:\n\n"
                "Error reading SSH protocol banner\n\n"
            ),
            "NetmikoTimeoutException: A paramiko SSHException occurred during "
            "connection creation: Error reading SSH protocol banner",
        ),
        (TimeoutError(), "TimeoutError: not finished within the job's timeout of 10s"),
        (ValueError(), "ValueError"),
    ],
)
def test_failure_reason(exception, reason):
    job = saq.Job(function="refused", timeout=10)
    assert failure_reason({"job": job, "exception": exception}) == reason
