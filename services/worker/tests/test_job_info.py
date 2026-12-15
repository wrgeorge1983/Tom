"""What log lines and statistics say about a job."""

import time

import pytest
import saq

from tom_shared.models import (
    InlineSSHCredential,
    NetmikoSendCommandModel,
    StoredCredential,
)
from tom_worker.exceptions import GatingException
from tom_worker.job_info import format_age, job_age, job_info
from tom_worker.retry_handler import RetryHandler

QUEUE = saq.Queue.from_url("redis://localhost")


def device_job(device_name: str | None = None, credential=None) -> saq.Job:
    model = NetmikoSendCommandModel(
        host="192.0.2.10",
        port=22,
        device_name=device_name,
        device_type="cisco_ios",
        commands=["show version", "show clock"],
        credential=credential or StoredCredential(credential_id="lab"),
    )
    return saq.Job(
        function="send_commands_netmiko",
        kwargs={"json": model.model_dump_json()},
        queue=QUEUE,
    )


def test_inventory_job_is_labelled_with_name_and_address():
    info = job_info(device_job(device_name="router1"))

    assert info.label == "router1 (192.0.2.10:22)"
    assert info.host == "192.0.2.10"
    assert info.commands == ["show version", "show clock"]


def test_job_without_an_inventory_name_is_labelled_with_its_address():
    assert job_info(device_job()).label == "192.0.2.10:22"


def test_stored_credential_is_identified():
    assert job_info(device_job()).credential_id == "lab"


def test_inline_credential_has_no_id_and_is_not_exposed():
    job = device_job(credential=InlineSSHCredential(username="admin", password="hunter2"))

    info = job_info(job)

    assert info.credential_id is None
    assert "hunter2" not in repr(info)


@pytest.mark.parametrize(
    "kwargs", [None, {}, {"json": "not json"}, {"json": "{}"}], ids=str
)
def test_job_that_targets_no_device_is_unknown(kwargs):
    job = saq.Job(function="list_credentials", kwargs=kwargs, queue=QUEUE)

    info = job_info(job)

    assert info.label == "unknown"
    assert info.host == "unknown"
    assert info.commands == []


def test_age_counts_from_when_the_job_was_created():
    job = device_job()
    job.queued = int((time.time() - 90) * 1000)

    assert job_age(job) == pytest.approx(90, abs=2)
    assert format_age(job_age(job)) in {"age 89s", "age 90s", "age 91s"}


def test_age_of_a_job_never_enqueued_is_unknown():
    job = device_job()

    assert job_age(job) is None
    assert format_age(job_age(job)) == "age unknown"


def test_busy_device_error_identifies_the_device_by_its_label():
    job = device_job(device_name="router1")
    job.attempts = 1
    label = job_info(job).label

    with pytest.raises(GatingException, match=r"Device router1 \(192\.0\.2\.10:22\) stayed busy"):
        RetryHandler.handle_device_busy(job, label, max_queue_wait=0)
