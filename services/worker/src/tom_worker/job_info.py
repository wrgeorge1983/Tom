"""What log lines and statistics say about a job."""

import json
import time
from dataclasses import dataclass, field
from typing import Optional

from saq.job import Job

from tom_shared.models import device_label


@dataclass
class JobInfo:
    # Address the worker connects to, or "unknown" for a job without one.
    host: str = "unknown"
    # How log lines identify the device. See tom_shared.models.device_label.
    label: str = "unknown"
    # What the device's lease and line are kept under, or None without a device.
    device_id: Optional[str] = None
    commands: list[str] = field(default_factory=list)
    credential_id: Optional[str] = None


def job_info(job: Job) -> JobInfo:
    """Read the device and commands from a job's arguments.

    Jobs that do not target a device, and jobs whose arguments cannot be
    read, are described as "unknown" rather than failing the caller.
    """
    try:
        data = json.loads((job.kwargs or {})["json"])
        host = data["host"]
    except (KeyError, TypeError, ValueError):
        return JobInfo()

    port = data.get("port", 22)
    credential = data.get("credential") or {}
    return JobInfo(
        host=host,
        label=device_label(host, port, data.get("device_name")),
        device_id=f"{host}:{port}",
        commands=data.get("commands") or [],
        credential_id=credential.get("credential_id"),
    )


def job_age(job: Job) -> Optional[float]:
    """Seconds since the job was created, however many times it has been
    re-queued since. None when the job has never been enqueued."""
    if not job.queued:
        return None
    return time.time() - job.queued / 1000


def format_age(age: Optional[float]) -> str:
    return "age unknown" if age is None else f"age {age:.0f}s"
