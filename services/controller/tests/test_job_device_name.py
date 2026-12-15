"""Jobs carry the inventory name of their device, so worker log lines can show it."""

import pytest
import saq
from fastapi import FastAPI
from starlette.requests import Request

from tom_controller.api.device import (
    ConfigJobExecutionParams,
    JobExecutionParams,
    _execute_config_device_job,
    _execute_device_job,
)
from tom_controller.api.models import RawCommandRequest
from tom_controller.api.raw import send_netmiko_command
from tom_controller.inventory.inventory import DeviceConfig
from tom_shared.models.models import StoredCredential

pytestmark = pytest.mark.integration

DEVICE = DeviceConfig(
    adapter="netmiko",
    adapter_driver="cisco_ios",
    host="192.0.2.10",
    credential_id="default",
)
CREDENTIAL = StoredCredential(credential_id="default")


async def test_command_job_carries_the_inventory_name(queue, queued_job_arguments):
    params = JobExecutionParams(
        queue=queue,
        device_config=DEVICE,
        commands=["show version"],
        credential=CREDENTIAL,
        use_cache=False,
        cache_refresh=False,
        cache_ttl=None,
        wait=False,
        timeout=10,
    )

    await _execute_device_job(params, "router1", raw_output=False)

    arguments = await queued_job_arguments()
    assert arguments["device_name"] == "router1"
    assert arguments["host"] == "192.0.2.10"


async def test_config_job_carries_the_inventory_name(queue, queued_job_arguments):
    params = ConfigJobExecutionParams(
        queue=queue,
        device_config=DEVICE,
        config_lines=["hostname router1"],
        credential=CREDENTIAL,
        wait=False,
        timeout=10,
    )

    await _execute_config_device_job(params, "router1")

    arguments = await queued_job_arguments()
    assert arguments["device_name"] == "router1"


async def test_raw_request_has_no_inventory_name(queue, queued_job_arguments):
    app = FastAPI()
    app.state.queue = queue
    body = RawCommandRequest(
        host="192.0.2.10",
        device_type="cisco_ios",
        command="show version",
        credential_id="default",
    )

    await send_netmiko_command(Request({"type": "http", "app": app}), body)

    arguments = await queued_job_arguments()
    assert arguments["device_name"] is None
